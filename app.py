#!/usr/bin/env python3
import aws_cdk as cdk

from todo_app.todo_app_stack import TodoAppStack

app = cdk.App()
TodoAppStack(app, "TodoAppStackV2", env=cdk.Environment(region="ap-northeast-1"))  # 東京リージョン

app.synth()
