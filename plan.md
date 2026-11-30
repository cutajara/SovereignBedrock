# Bedrock Data-Sovereignty CDK App (Python)

## Architecture Overview

```mermaid
flowchart TB
    subgraph AWS["AWS Account — ap-southeast-2 (hardcoded in app.py)"]
        PARAM_ACCT["CfnParameter: AwsAccountId\n(informational only — not wired to any resource)"]
        IAM["IAM Managed Policy: BedrockRegionScopedInvoke\nAllow: in-region foundation-model ARNs\nDeny: any inference-profile ARN\nDeny: requests outside ap-southeast-2"]
        BEDROCK["Amazon Bedrock\nfoundation models — ap-southeast-2 only"]
        TRAIL["CloudTrail: BedrockDataEventsTrail\nBedrock data events only\n(who / when / model ARN — never content)"]
        S3B["S3 Bucket: TrailBucket\n(encrypted, private, versioned)"]
        CWL["CloudWatch Logs\n(trail mirror)"]
        PARAM_EMAIL["CfnParameter: BudgetAlertEmail"]
        BUDGET["AWS Budget: BedrockMonthlyBudget\nCost filter: Amazon Bedrock · $500/mo"]
        SNS["SNS Topic: BedrockBudgetAlertTopic"]
    end

    LAPTOP["Laptop (boto3)\nover the public internet"]

    IAM -. "must be attached manually\nto the IAM user/role boto3 uses" .-> LAPTOP
    LAPTOP -- "InvokeModel / Converse" --> BEDROCK
    BEDROCK -. API calls .-> TRAIL
    TRAIL --> S3B
    TRAIL --> CWL
    BUDGET --> SNS
    PARAM_EMAIL -. subscribes .-> SNS

    classDef locked fill:#2d3748,stroke:#f56565,color:#fff
    class IAM locked
```

*No VPC in this design — see "Network Layer — Omitted" below. The IAM policy (region + resource-type scoping) and CloudTrail (connection/audit visibility) are what actually carry the data-sovereignty and auditability requirements for a laptop/personal-use access pattern. AWS Budgets alerts on Bedrock spend via SNS + email.*

## Context

Infrastructure that lets an AWS account use Amazon Bedrock while satisfying governance constraints AWS does not enforce by default:

- Bedrock model calls can silently cross regions (cross-region inference profiles), which breaks data-sovereignty guarantees unless explicitly blocked.
- Bedrock's "model invocation logging" feature, if enabled, persists full prompt/completion text — the opposite of what's wanted here.
- There's no cost guardrail on Bedrock usage by default.

**Confirmed end state: personal/laptop use via boto3, not an AWS-hosted application.** This was clarified partway through the build and changed the design materially — see "Network Layer — Omitted" below. Earlier drafts of this plan assumed a VPC-based architecture; that work was built, then deliberately removed once the real access pattern was confirmed.

Decisions actually reflected in the current code (not all of these match the original draft of this plan):
- **Python**, single flat `GatewayStack` (no `constructs/` subpackage — the original plan's `NetworkConstruct`/`GovernanceConstruct`/`LoggingConstruct` split was never built; everything lives directly in `gateway_stack.py`).
- **Region is a hardcoded literal** (`"ap-southeast-2"`) in `app.py`'s `cdk.Environment(region=...)` — not read from an environment variable, and there's no `RegionLockAspect`/synth-time guard beyond that literal pin.
- **Account is intentionally left out of `env=`** (stays account-agnostic, resolved per-deploy via the `AWS::AccountId` pseudo-parameter) — a separate `AwsAccountId` `CfnParameter` exists for visibility/flexibility per explicit instruction, but isn't functionally wired to anything.
- **No VPC, no PrivateLink, no VPC Flow Logs** — removed after confirming the laptop-only end state (see below).
- **No separate VPC endpoint policy** — there's no endpoint to attach one to anymore; the IAM managed policy is the only enforcement layer.
- CloudTrail data events for Bedrock + an explicit "never configure model-invocation-logging" comment.
- AWS Budget scoped to Bedrock spend, SNS + email alerting.
- **Node.js is required for `aws_cdk` itself**, independent of the separate `aws-cdk` CLI package — see Toolchain below.

## Network Layer — Omitted (was built, then removed)

A VPC with isolated subnets, a shared security group, and 5 PrivateLink endpoints (`bedrock-runtime`, `bedrock`, `sts`, `logs`, `s3`) was built and working. It was removed once it became clear the real access pattern is personal/laptop use via boto3 over the public internet — a VPC only adds protection for a workload actually *running inside AWS* (EC2/ECS/Lambda) calling Bedrock from within it; a laptop never touches it at all. Keeping it would have meant paying for 4 Interface endpoints (billed hourly per-AZ, roughly USD 50–60/month in `ap-southeast-2`, order of magnitude — verify against the current AWS Pricing Calculator) that no traffic would ever reach.

This is documented in code as well: `gateway_stack.py` has an `INTENTIONALLY OMITTED` comment block at the point where the VPC used to be, explaining the same reasoning, so a future reader doesn't mistake the absence for an oversight. **If an AWS-hosted consumer gets added later, reintroducing a VPC + endpoint policy for that specific workload is a deliberate follow-up decision, not something to silently skip.**

## Region Lock

Actual mechanism (simpler than originally planned):
- `app.py` passes a **literal string** region into `cdk.Environment(region="ap-southeast-2")` when instantiating `GatewayStack`. This pins the deploy's region at synth time regardless of the deployer's local AWS profile/region.
- `account` is omitted from `Environment(...)`, so the stack stays account-agnostic — any `self.account`-derived ARN resolves correctly per-deploy via CloudFormation's `AWS::AccountId` pseudo-parameter.
- There is **no environment-variable-driven region input**, no regex validation, and no `RegionLockAspect`/`Aspects.of(stack).add(...)` guard — those were in the original plan draft but were never implemented. The literal string in `app.py` is the entire region-lock mechanism today.

## Data Sovereignty on Models

Single resource in `gateway_stack.py`, `bedrock_invoke_policy` (`iam.ManagedPolicy`, logical ID `BedrockRegionScopedInvoke`), three statements:
1. **Allow** `bedrock:InvokeModel` / `InvokeModelWithResponseStream` / `Converse` / `ConverseStream` on `arn:aws:bedrock:ap-southeast-2::foundation-model/*`, with an `aws:RequestedRegion` condition as a second check.
2. **Deny** the same actions on any `arn:aws:bedrock:*:*:inference-profile/*` — the whole resource type, not just known geographic prefixes (an earlier, narrower prefix-based version was reconsidered as insufficiently robust against AWS adding new inference-profile geographies).
3. **Deny** the same actions on `*` whenever `aws:RequestedRegion` isn't `ap-southeast-2` — catches calls made from a client/role pointed at a different region entirely.

No VPC endpoint policy exists anymore (no VPC to attach one to) — this `ManagedPolicy` is the sole enforcement layer. It does nothing until attached to a specific IAM user/role; its ARN is exported via `CfnOutput("BedrockInvokePolicyArn", ...)` for that purpose. **By design, it has no network-origin restriction** (no `aws:SourceVpce`, no VPC) — the confirmed use case is direct internet access from a laptop, not a network-isolated workload.

## Budget

- `CfnParameter("BudgetAlertEmail", type="String")` — required at deploy time, no default; supplied via `--parameter-overrides BudgetAlertEmail=<email>`.
- `sns.Topic("BedrockBudgetAlertTopic")` with a resource policy allowing the `budgets.amazonaws.com` service principal to `sns:Publish`, plus an `EmailSubscription` using the parameter above (requires manual confirmation by the recipient after first deploy — unavoidable, SNS always requires this).
- `budgets.CfnBudget("BedrockMonthlyBudget")`: `COST` type, `MONTHLY`, `cost_filters={"Service": ["Amazon Bedrock"]}`, limit set by the `BEDROCK_BUDGET_MONTHLY_USD = 500` constant in code (not a parameter — change it in `gateway_stack.py` to adjust).
- Three notification tiers, all routed to the SNS topic: `ACTUAL > 80%` (early warning), `ACTUAL > 100%` (limit already exceeded), `FORECASTED > 100%` (AWS's own forecast projects an overrun even if actual spend hasn't reached it yet).
- Budget name/ID exported via `CfnOutput("BedrockBudgetName", ...)`.

## Logging — connections only, never content

- `s3.Bucket("TrailBucket")`: `BLOCK_ALL` public access, S3-managed encryption, `enforce_ssl=True`, versioned. (No KMS key — S3-managed SSE was judged sufficient; no separate CloudWatch Logs KMS key either, since there's no VPC Flow Logs group anymore to encrypt.)
- `cloudtrail.Trail("BedrockDataEventsTrail")`: single-region (`is_multi_region_trail=False`), `include_global_service_events=False`, mirrored to CloudWatch Logs.
- Bedrock data-event scoping is done via the **L1 escape hatch** (`trail.node.default_child.advanced_event_selectors = [...]`), because the L2 `Trail` construct's `DataResourceType` enum only models Lambda/S3 in the installed `aws-cdk-lib` version — Bedrock isn't exposed through the L2 convenience API yet. Field selectors: `eventCategory == "Data"` (data-plane only) + `eventSource == "bedrock.amazonaws.com"`. Note the CDK property name is `equal_to`, not `equals` — confirmed against the installed library's jsii spec, since it differs from CloudTrail's own API documentation for the same concept.
- A prominent `INTENTIONALLY OMITTED` comment in code states that Bedrock **model-invocation logging** (the feature that would persist prompt/completion text) is never configured here, and why.
- **No VPC Flow Logs** — there's no VPC anymore to attach them to.

## Project Layout (actual, on disk)

```
Gateway/
├── app.py                 # App() + GatewayStack instantiation with env=Environment(region="ap-southeast-2")
├── cdk.json                # scaffold leftover; not read by anything (no CDK CLI in use)
├── requirements.txt         # aws-cdk-lib>=2.150.0,<3.0.0 ; constructs>=10.0.0,<11.0.0 (installed: 2.278.0)
├── requirements-dev.txt     # pytest
├── README.md                # no-CDK-CLI workflow notes
├── plan.md                  # this file
├── .gitignore
├── source.bat
├── gateway/
│   ├── __init__.py
│   └── gateway_stack.py     # the entire stack — IAM policy, CloudTrail, Budget (no constructs/ split)
└── tests/
    ├── __init__.py
    └── unit/
        ├── __init__.py
        └── test_gateway_stack.py   # still the unmodified cdk-init placeholder — see Open Items
```

There is no `region_guard.py` and no `gateway/constructs/` subpackage — both were in the original plan draft but were never built; the single-file structure above is what actually exists.

## Toolchain — No CDK CLI / No npm

- `pip install -r requirements.txt -r requirements-dev.txt` — `aws-cdk-lib` and `constructs` are plain pip packages.
- **Important discovery, not in the original plan**: even without the separate `aws-cdk` npm CLI package, the Python `aws_cdk` library itself requires a **local Node.js runtime**. It's built via jsii, which bridges every Python call to a background Node.js process running the real (TypeScript) implementation. Confirmed directly: `import aws_cdk` fails with `FileNotFoundError: node` on this machine, which has neither Node nor npm installed. This needs no npm registry access and no `aws-cdk` CLI install — only the `node` binary itself, on `PATH`. Plan is to run `python app.py` inside a container that has Node.js available; nothing else about the workflow changes once that's in place.
- **Not yet done**: `GatewayStack` has not been given `synthesizer=cdk.LegacyStackSynthesizer()`. Without it, the default `DefaultStackSynthesizer` requires the target account/region to already be `cdk bootstrap`-ed (an S3 staging bucket + SSM parameter). Since this stack has no Lambda/Docker assets needing staging, the legacy synthesizer would avoid that requirement — but it hasn't been added to the code yet. This is a real open item, not just a nice-to-have, before a first deploy attempt via plain `aws cloudformation deploy`.
- **Synth**: `python app.py` → writes `cdk.out/GatewayStack.template.json`.
- **Deploy** (AWS CLI, not CDK CLI):
  ```
  aws cloudformation deploy \
    --template-file cdk.out/GatewayStack.template.json \
    --stack-name GatewayStack \
    --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM \
    --region ap-southeast-2 \
    --parameter-overrides AwsAccountId=<your-account-id> BudgetAlertEmail=<your-email>
  ```
- **Tests**: `pytest` runs without any CLI — but see Open Items, the test file itself hasn't been updated to match the real resources yet.

## Post-Deploy: Attaching the Policy

The `BedrockRegionScopedInvoke` managed policy does nothing until attached to the specific IAM identity boto3 will use:
```
aws iam attach-user-policy --user-name <your-iam-username> --policy-arn <BedrockInvokePolicyArn output>
```
(or `attach-role-policy` if using an SSO/assumed role instead). Configure the boto3 Bedrock client with `region_name="ap-southeast-2"` — this is what makes the policy's `aws:RequestedRegion` condition relevant. Deploy-time credentials (used to create the VPC-less stack's resources) and invoke-time credentials (the narrow Bedrock-only identity) are different concerns — don't assume they need to be the same identity.

## Open Items

- **`LegacyStackSynthesizer` not yet added** to `GatewayStack` — needed before a clean `aws cloudformation deploy` without a prior `cdk bootstrap`.
- **Node.js runtime** needs to be available wherever `python app.py` actually runs (container plan, not yet set up).
- **`tests/unit/test_gateway_stack.py` still has the unmodified cdk-init placeholder** (references a nonexistent SQS queue) — not yet updated to assert against the real resources (IAM Allow/Deny statements, CloudTrail advanced event selectors, Budget cost filter/amount).
- **`BEDROCK_BUDGET_MONTHLY_USD` is a hardcoded Python constant**, not a parameter — consider promoting it to a `CfnParameter` if the threshold needs to vary per deploy without a code change.
- **No network-origin restriction on the IAM policy by design** (confirmed laptop/personal end state) — revisit only if an AWS-hosted consumer is added later; see "Network Layer — Omitted" above.
- `AwsAccountId` `CfnParameter` is currently informational only (unused by any resource) — fine as-is per explicit instruction, but worth remembering if it looks like dead code later.
