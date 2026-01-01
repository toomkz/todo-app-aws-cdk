#!/usr/bin/env python3
from aws_cdk import App

from todo_app.todo_app_stack import TodoAppStack

app = App()
TodoAppStack(app, "TodoAppStack", env={"region": "ap-northeast-1"})  # 東京リージョン

app.synth()
