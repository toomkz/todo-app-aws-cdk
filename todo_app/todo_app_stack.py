import aws_cdk as cdk
from aws_cdk import (
    Duration,
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_ecs_patterns as ecs_patterns,
    aws_rds as rds,
    aws_apigateway as apigateway,
    aws_s3 as s3,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_iam as iam,
    aws_logs as logs,
)
from constructs import Construct
import os

class TodoAppStack(cdk.Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # VPC の作成
        vpc = ec2.Vpc(self, "TodoAppVpc",
            max_azs=2,
            nat_gateways=1,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24
                ),
                ec2.SubnetConfiguration(
                    name="private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=24
                )
            ]
        )

        # PostgreSQL の作成 (Serverlessモードではなく通常のRDSインスタンスに変更)
        db_security_group = ec2.SecurityGroup(
            self, "DBSecurityGroup",
            vpc=vpc,
            allow_all_outbound=True,
            description="Security group for RDS"
        )
        
        # 通常のPostgreSQLデータベースクラスターに変更
        db_cluster = rds.DatabaseCluster(self, "TodoDatabase",
            engine=rds.DatabaseClusterEngine.aurora_postgres(
                version=rds.AuroraPostgresEngineVersion.VER_13_4
            ),
            instances=1,
            instance_props=rds.InstanceProps(
                vpc=vpc,
                vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
                instance_type=ec2.InstanceType.of(ec2.InstanceClass.BURSTABLE3, ec2.InstanceSize.SMALL),
                security_groups=[db_security_group]
            ),
            default_database_name="tododb",
            removal_policy=cdk.RemovalPolicy.DESTROY  # 開発環境用
        )

        # ECS クラスターの作成
        cluster = ecs.Cluster(self, "TodoAppCluster", vpc=vpc)

        # ローカルのDockerfileからイメージを作成
        docker_dir = os.path.join(os.path.dirname(__file__), "docker")
        container_image = ecs.ContainerImage.from_asset(docker_dir)

        # Fargate タスク実行ロール
        task_execution_role = iam.Role(self, "TaskExecutionRole",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com")
        )
        task_execution_role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AmazonECSTaskExecutionRolePolicy")
        )
        
        # タスク定義
        task_definition = ecs.FargateTaskDefinition(self, "TodoAppTaskDef",
            execution_role=task_execution_role,
            cpu=256,
            memory_limit_mib=512
        )

        # コンテナ定義（バックエンド API）
        container = task_definition.add_container("TodoApiContainer",
            image=container_image,
            logging=ecs.LogDrivers.aws_logs(
                stream_prefix="todo-api",
                log_retention=logs.RetentionDays.ONE_WEEK
            ),
            environment={
                "DB_HOST": db_cluster.cluster_endpoint.hostname,
                "DB_NAME": "tododb",
                "DB_PORT": "5432"
            },
            secrets={
                "DB_USERNAME": ecs.Secret.from_secrets_manager(db_cluster.secret, "username"),
                "DB_PASSWORD": ecs.Secret.from_secrets_manager(db_cluster.secret, "password")
            }
        )
        
        # コンテナのポートマッピング
        container.add_port_mappings(ecs.PortMapping(container_port=8000))

        # Fargate サービス
        fargate_service = ecs_patterns.ApplicationLoadBalancedFargateService(self, "TodoApiService",
            cluster=cluster,
            task_definition=task_definition,
            public_load_balancer=True,
            desired_count=2
        )
        
        # コンテナのヘルスチェック設定
        fargate_service.target_group.configure_health_check(
            path="/",
            healthy_http_codes="200",
            interval=Duration.seconds(60),
            timeout=Duration.seconds(5)
        )
        
        # スケーリングの設定
        scaling = fargate_service.service.auto_scale_task_count(
            max_capacity=4
        )
        
        scaling.scale_on_cpu_utilization("CpuScaling",
            target_utilization_percent=70,
            scale_in_cooldown=Duration.seconds(60),
            scale_out_cooldown=Duration.seconds(60)
        )

        # DB接続を許可するセキュリティグループルールの追加
        db_security_group.add_ingress_rule(
            fargate_service.service.connections.security_groups[0],
            ec2.Port.tcp(5432),
            "Allow from ECS"
        )

        # S3バケットの作成（フロントエンド用）
        website_bucket = s3.Bucket(self, "TodoWebsiteBucket",
            removal_policy=cdk.RemovalPolicy.DESTROY,  # 開発環境用
            auto_delete_objects=True,              # 開発環境用
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL
        )

        # CloudFront ディストリビューション
        distribution = cloudfront.Distribution(self, "TodoDistribution",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3Origin(website_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD
            ),
            additional_behaviors={
                "/api/*": cloudfront.BehaviorOptions(
                    origin=origins.LoadBalancerV2Origin(fargate_service.load_balancer),
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL
                )
            }
        )

        # API Gateway で ECS Fargate と直接統合
        api = apigateway.RestApi(self, "TodoApi",
            deploy_options=apigateway.StageOptions(
                stage_name="dev"
            )
        )
        
        # API Gatewayインテグレーション - プロキシリソース
        proxy_resource = api.root.add_resource("{proxy+}")
        proxy_resource.add_method(
            "ANY",
            apigateway.HttpIntegration(
                f"http://{fargate_service.load_balancer.load_balancer_dns_name}/{{proxy}}",
                http_method="ANY",
                proxy=True
            )
        )
        
        # API Gatewayインテグレーション - ルートリソース
        api.root.add_method(
            "GET",
            apigateway.HttpIntegration(
                f"http://{fargate_service.load_balancer.load_balancer_dns_name}/",
                http_method="GET"
            )
        )

        # 出力
        cdk.CfnOutput(self, "WebsiteBucketName", value=website_bucket.bucket_name)
        cdk.CfnOutput(self, "CloudFrontURL", value=f"https://{distribution.distribution_domain_name}")
        cdk.CfnOutput(self, "LoadBalancerDNS", value=fargate_service.load_balancer.load_balancer_dns_name)
        cdk.CfnOutput(self, "ApiGatewayURL", value=api.url)
        cdk.CfnOutput(self, "DBEndpoint", value=db_cluster.cluster_endpoint.hostname)