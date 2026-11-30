from aws_cdk import (
    # Duration,
    Stack,
    # aws_sqs as sqs,
    aws_iam as iam,
    aws_cloudtrail as cloudtrail,
    aws_s3 as s3,
    aws_sns as sns,
    aws_sns_subscriptions as sns_subs,
    aws_budgets as budgets,
    CfnParameter,
    CfnOutput
)
from constructs import Construct


class GatewayStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # The code that defines your stack goes here

        # example resource
        # queue = sqs.Queue(
        #     self, "GatewayQueue",
        #     visibility_timeout=Duration.seconds(300),
        # )

        # INTENTIONALLY OMITTED: no VPC / VPC Endpoints / security group in this stack. The original
        # design called for "a VPC with everything within it" and we built one (isolated subnets, no
        # NAT/IGW, PrivateLink endpoints for bedrock-runtime/bedrock/sts/logs/s3) — but that only adds
        # real protection for a workload actually *running inside AWS* (EC2/ECS/Lambda) calling Bedrock
        # from within that VPC. The confirmed end state here is personal/laptop use via boto3 over the
        # public internet, which never touches a VPC at all. Keeping the VPC would have meant paying
        # ~USD 50-60/month for 4 Interface endpoints (billed hourly per-AZ regardless of use) that no
        # traffic would ever reach. Data sovereignty and auditability for this use case are carried
        # entirely by the IAM policy below (region + resource-type scoping) and the CloudTrail trail
        # further down (who/when/which-model-ARN) — neither depends on network path. If an AWS-hosted
        # consumer gets added later, reintroducing a VPC + endpoint policy for that workload specifically
        # is a deliberate, separate decision, not something to silently re-add here.

        # Every Bedrock API that carries prompt/response content, in one place. Deliberately includes
        # Converse/ConverseStream (the newer unified chat API) alongside InvokeModel* — a policy that
        # only covered InvokeModel* would leave Converse as an open bypass if anything else ever
        # granted it.
        invoke_actions = [
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream",
        "bedrock:Converse",
        "bedrock:ConverseStream",
        ]

        # THE data-sovereignty control. This is an IAM *identity* policy — it only does anything once
        # attached to a role/user that calls Bedrock (none is attached yet; see the CfnOutput below).
        # Three statements, each doing a distinct job:
        #
        #   1. AllowInRegionFoundationModelInvoke — the only thing this policy permits: invoking a
        #      foundation-model ARN literally scoped to this stack's own region (self.region resolves
        #      to "ap-southeast-2" at synth time since it's pinned via env= in app.py). The extra
        #      aws:RequestedRegion condition is redundant with the ARN's own region segment right now,
        #      but keeps this statement correct even if someone later copies it elsewhere and forgets
        #      to update the resource ARN.
        #
        #   2. DenyAnyInferenceProfileInvoke — blocks every Bedrock inference-profile ARN outright,
        #      not just ones matching a known prefix (us./eu./apac.). Inference profiles are how a
        #      single InvokeModel call can get fanned out across multiple regions behind the scenes —
        #      even an "apac."-prefixed profile called from ap-southeast-2 can execute in a different
        #      APAC region. Denying the whole resource type is robust to AWS adding new profile
        #      geographies later; a prefix denylist would not be.
        #
        #   3. DenyInvokeOutsideRegion — blocks invocation regardless of resource ARN if the API call
        #      itself wasn't made against the ap-southeast-2 endpoint. Catches things the ARN-based
        #      rules above can't, e.g. a role used from a Lambda/SDK client in another region entirely.
        #
        # In IAM, an explicit Deny always wins over any Allow granted elsewhere — so statements 2 and 3
        # hold even if a broader managed policy (e.g. AmazonBedrockFullAccess) is later attached to the
        # same role. What this can't do: protect against a *different* role that never had this policy
        # attached, or against someone with IAM-admin rights simply detaching it. That's a structural
        # limit of any identity-based policy, not something fixable at this layer — the next rung up is
        # an AWS Organizations SCP, which sits outside this account's IAM surface entirely.
        #
        # Deliberate scope: this policy restricts WHERE (region) and WHAT (resource type) can be
        # invoked, but not WHO or FROM WHERE — there's no network-origin restriction (no VPC, no
        # aws:SourceVpce condition) since the confirmed use case is direct laptop/personal access over
        # the public internet via boto3, not a network-isolated workload. If that changes later (an
        # AWS-hosted consumer gets added), a VPC + network-origin condition would be the right follow-up.
        bedrock_invoke_policy = iam.ManagedPolicy(
        self, "BedrockRegionScopedInvoke",
        statements=[
            iam.PolicyStatement(
                sid="AllowInRegionFoundationModelInvoke",
                effect=iam.Effect.ALLOW,
                actions=invoke_actions,
                resources=[f"arn:aws:bedrock:{self.region}::foundation-model/*"],
                conditions={"StringEquals": {"aws:RequestedRegion": self.region}},
            ),
            iam.PolicyStatement(
                sid="DenyAnyInferenceProfileInvoke",
                effect=iam.Effect.DENY,
                actions=invoke_actions,
                resources=["arn:aws:bedrock:*:*:inference-profile/*"],
            ),
            iam.PolicyStatement(
                sid="DenyInvokeOutsideRegion",
                effect=iam.Effect.DENY,
                actions=invoke_actions,
                resources=["*"],
                conditions={"StringNotEquals": {"aws:RequestedRegion": self.region}},
            ),
        ],
        )

        # This ManagedPolicy does nothing on its own until it's attached to a role. Exporting the ARN
        # here so whatever role ends up calling Bedrock — in this stack or another one — can attach it
        # explicitly (iam.ManagedPolicy.from_managed_policy_arn(...)).
        CfnOutput(self, "BedrockInvokePolicyArn", value=bedrock_invoke_policy.managed_policy_arn)

        # Destination bucket for the CloudTrail trail below. block_public_access + enforce_ssl (rejects
        # any non-HTTPS request via a bucket-policy condition) + S3-managed encryption are the standard
        # "this bucket holds audit data, not application data" hardening baseline. versioned=True means
        # a delivered log object can't be silently overwritten/destroyed without leaving a trace.
        trail_bucket = s3.Bucket(
        self, "TrailBucket",
        block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
        encryption=s3.BucketEncryption.S3_MANAGED,
        enforce_ssl=True,
        versioned=True,
        )

        # The trail itself. is_multi_region_trail=False keeps this consistent with the rest of the
        # stack's single-region intent — a multi-region trail would start capturing events from every
        # region in the account, which doesn't match "this is a region-scoped stack." Same reasoning for
        # include_global_service_events=False: we don't need IAM/other global-service management events
        # for what this trail exists to prove (who called Bedrock, when, on which model ARN).
        # send_to_cloud_watch_logs=True gives a second, queryable copy alongside the S3 copy.
        trail = cloudtrail.Trail(
        self, "BedrockDataEventsTrail",
        bucket=trail_bucket,
        is_multi_region_trail=False,
        include_global_service_events=False,
        send_to_cloud_watch_logs=True,
        )

        # The L2 Trail construct's own add_event_selector()/DataResourceType only know about Lambda and
        # S3 data events in this CDK version — Bedrock isn't modeled there yet. trail.node.default_child
        # reaches past the L2 convenience wrapper to the underlying L1 CfnTrail resource (the actual
        # CloudFormation resource type), which does support Bedrock via "advanced event selectors."
        # Field selector logic: eventCategory=Data narrows to actual API invocations (not management
        # events like role changes), eventSource=bedrock.amazonaws.com narrows further to just Bedrock's
        # calls within that. Note "equal_to", not "equals" — the CloudFormation resource schema uses a
        # different property name than CloudTrail's own API docs do for the same concept; verified
        # against the installed aws-cdk-lib's jsii spec rather than assumed from memory.
        cfn_trail = trail.node.default_child
        cfn_trail.advanced_event_selectors = [
        cloudtrail.CfnTrail.AdvancedEventSelectorProperty(
            name="BedrockDataEvents",
            field_selectors=[
                cloudtrail.CfnTrail.AdvancedFieldSelectorProperty(field="eventCategory", equal_to=["Data"]),
                cloudtrail.CfnTrail.AdvancedFieldSelectorProperty(field="eventSource", equal_to=["bedrock.amazonaws.com"]),
            ],
        ),
        ]

        # INTENTIONALLY OMITTED: Bedrock model-invocation logging (the feature that would persist
        # prompt/completion text to CloudWatch Logs or S3) is never configured in this stack.
        # The trail above captures who/when/which-model-ARN only, never request/response bodies.
        # Do not add a model-invocation-logging configuration without a separate, deliberate
        # data-governance decision.

        # Deploy-time input for where budget alerts get sent — same pattern as AwsAccountId above: a
        # CfnParameter rather than a hardcoded address, so this template stays reusable across deploys/
        # people without a code change.
        budget_alert_email = CfnParameter(
        self, "BudgetAlertEmail", type="String",
        description="Email address to notify for Bedrock budget alerts",
        )

        # SNS topic as the actual notification channel. The email subscription needs manual confirmation
        # by the recipient after first deploy (SNS always requires this for new subscriptions — nothing
        # CDK/CloudFormation can do about that). The resource policy below is required, not optional:
        # AWS Budgets publishes to this topic as the budgets.amazonaws.com service principal, and SNS
        # topics deny all publishers by default unless explicitly granted.
        budget_alert_topic = sns.Topic(self, "BedrockBudgetAlertTopic")
        budget_alert_topic.add_subscription(sns_subs.EmailSubscription(budget_alert_email.value_as_string))
        budget_alert_topic.add_to_resource_policy(
        iam.PolicyStatement(
            effect=iam.Effect.ALLOW,
            principals=[iam.ServicePrincipal("budgets.amazonaws.com")],
            actions=["sns:Publish"],
            resources=[budget_alert_topic.topic_arn],
        )
        )

        # Starting threshold — easy to find and change here rather than buried inline below.
        BEDROCK_BUDGET_MONTHLY_USD = 500

        # cost_filters={"Service": ["Amazon Bedrock"]} is what scopes this to Bedrock spend specifically
        # rather than the whole account's bill. Three notification tiers, each catching a different
        # failure mode:
        #   - ACTUAL > 80%:  early warning while there's still room to react before the limit is hit.
        #   - ACTUAL > 100%: the limit has actually been exceeded — this already happened.
        #   - FORECASTED > 100%: AWS's own cost forecast projects this month will exceed the limit even
        #     though actual spend hasn't yet — catches a runaway trend before it becomes an overrun.
        # Each notification's subscriber is the SNS topic above (not direct email per-notification) so
        # there's one place to manage recipients rather than three.
        bedrock_budget = budgets.CfnBudget(
        self, "BedrockMonthlyBudget",
        budget=budgets.CfnBudget.BudgetDataProperty(
            budget_type="COST",
            time_unit="MONTHLY",
            budget_limit=budgets.CfnBudget.SpendProperty(
                amount=BEDROCK_BUDGET_MONTHLY_USD, unit="USD",
            ),
            cost_filters={"Service": ["Amazon Bedrock"]},
        ),
        notifications_with_subscribers=[
            budgets.CfnBudget.NotificationWithSubscribersProperty(
                notification=budgets.CfnBudget.NotificationProperty(
                    comparison_operator="GREATER_THAN",
                    notification_type="ACTUAL",
                    threshold=80,
                    threshold_type="PERCENTAGE",
                ),
                subscribers=[
                    budgets.CfnBudget.SubscriberProperty(
                        subscription_type="SNS", address=budget_alert_topic.topic_arn,
                    ),
                ],
            ),
            budgets.CfnBudget.NotificationWithSubscribersProperty(
                notification=budgets.CfnBudget.NotificationProperty(
                    comparison_operator="GREATER_THAN",
                    notification_type="ACTUAL",
                    threshold=100,
                    threshold_type="PERCENTAGE",
                ),
                subscribers=[
                    budgets.CfnBudget.SubscriberProperty(
                        subscription_type="SNS", address=budget_alert_topic.topic_arn,
                    ),
                ],
            ),
            budgets.CfnBudget.NotificationWithSubscribersProperty(
                notification=budgets.CfnBudget.NotificationProperty(
                    comparison_operator="GREATER_THAN",
                    notification_type="FORECASTED",
                    threshold=100,
                    threshold_type="PERCENTAGE",
                ),
                subscribers=[
                    budgets.CfnBudget.SubscriberProperty(
                        subscription_type="SNS", address=budget_alert_topic.topic_arn,
                    ),
                ],
            ),
        ],
        )

        # Budget name/ID, useful for finding this budget in the console or cross-referencing from
        # another stack without hunting through the Billing console.
        CfnOutput(self, "BedrockBudgetName", value=bedrock_budget.ref)