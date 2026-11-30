# SovereignBedrock

Create AWS Bedrock infrastructure to meet data sovereignty requirements.

CDK (Python) stack that deploys Amazon Bedrock usage governance for a single AWS account: an IAM policy scoping model invocation to one region and blocking cross-region inference profiles, a CloudTrail trail scoped to Bedrock data events (connection/audit visibility, never prompt/response content), and an AWS Budget with SNS/email alerting on Bedrock spend. See `plan.md` for the full design and rationale.

## No CDK CLI / no npm

This project is set up to run **without** the Node-based `cdk` CLI (`cdk init`,
`cdk synth`, `cdk deploy`, `cdk bootstrap`) since npm isn't installed on this
machine. Everything needed is pure Python — see `plan.md` for the full
rationale and design. In short:

```
$ python3 -m venv .venv
$ source .venv/bin/activate      # or source.bat on Windows
$ pip install -r requirements.txt -r requirements-dev.txt
```

Synthesize the CloudFormation template by running the app directly (this does
exactly what `cdk synth` would, writing to `cdk.out/`):

```
$ python app.py
```

Run the unit tests (pure Python, no CLI needed):

```
$ pytest
```

Deploy the synthesized template with the AWS CLI instead of `cdk deploy`:

```
$ aws cloudformation deploy \
    --template-file cdk.out/GatewayStack.template.json \
    --stack-name GatewayStack \
    --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM \
    --region ap-southeast-2 \
    --parameter-overrides AwsAccountId=<your-account-id> BudgetAlertEmail=<your-email>
```

After deploying, attach the exported `BedrockInvokePolicyArn` to whichever IAM user/role will call Bedrock — it does nothing until explicitly attached (see `plan.md`).

If npm/the CDK CLI becomes available later, it can be used as a drop-in
replacement for the `python app.py` / `aws cloudformation deploy` steps above
with no changes to the project structure.

## Useful commands (once the CDK CLI is available)

 * `cdk ls`          list all stacks in the app
 * `cdk synth`       emits the synthesized CloudFormation template
 * `cdk deploy`      deploy this stack to your default AWS account/region
 * `cdk diff`        compare deployed stack with current state
 * `cdk docs`        open CDK documentation
