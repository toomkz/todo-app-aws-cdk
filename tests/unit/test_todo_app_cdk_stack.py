import aws_cdk as core
import aws_cdk.assertions as assertions

from todo_app_cdk.todo_app_cdk_stack import TodoAppCdkStack

# example tests. To run these tests, uncomment this file along with the example
# resource in todo_app_cdk/todo_app_cdk_stack.py
def test_sqs_queue_created():
    app = core.App()
    stack = TodoAppCdkStack(app, "todo-app-cdk")
    template = assertions.Template.from_stack(stack)

#     template.has_resource_properties("AWS::SQS::Queue", {
#         "VisibilityTimeout": 300
#     })
