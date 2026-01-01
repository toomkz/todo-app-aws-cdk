from aws_cdk import (
    Stack, Duration, CfnOutput, RemovalPolicy,
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_ecs_patterns as ecs_patterns,
    aws_rds as rds,
    aws_apigateway as apigw,
    aws_s3 as s3,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_iam as iam,
    aws_logs as logs
)
from constructs import Construct
import os

class TodoAppStack(Stack):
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

        # PostgreSQL の作成 - ServerlessV2を使用
        db_security_group = ec2.SecurityGroup(
            self, "DBSecurityGroup",
            vpc=vpc,
            allow_all_outbound=True,
            description="Security group for RDS"
        )
        
        # DB サブネットグループ
        db_subnet_group = rds.SubnetGroup(self, "TodoDBSubnetGroup",
            description="Subnet group for Todo database",
            vpc=vpc,
            removal_policy=RemovalPolicy.DESTROY,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)
        )
        
        # Aurora PostgreSQL ServerlessV2クラスター
        scaling = rds.ServerlessScalingOptions(
            min_capacity=rds.AuroraCapacityUnit.ACU_2,  # 最小キャパシティ
            max_capacity=rds.AuroraCapacityUnit.ACU_8   # 最大キャパシティ
        )
        
        db_cluster = rds.DatabaseCluster(self, "TodoDatabase",
            engine=rds.DatabaseClusterEngine.aurora_postgres(version=rds.AuroraPostgresEngineVersion.VER_14_7),
            credentials=rds.Credentials.from_generated_secret("postgres", secret_name="todo-db-credentials"),
            instance_props=rds.InstanceProps(
                vpc=vpc,
                vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
                security_groups=[db_security_group],
                instance_type=ec2.InstanceType.of(ec2.InstanceClass.BURSTABLE3, ec2.InstanceSize.MEDIUM)
            ),
            default_database_name="tododb",
            removal_policy=RemovalPolicy.DESTROY,  # 開発環境用
            subnet_group=db_subnet_group,
            instances=1,  # Serverless V2では1インスタンスにする
            cluster_identifier="todo-db-cluster",  # クラスター識別子を指定
            writer_endpoint_address="todo-writer"  # ライターエンドポイント識別子
        )
        
        # ServerlessV2の設定をCfnDBClusterに適用
        cfn_db_cluster = db_cluster.node.default_child
        cfn_db_cluster.add_property_override("ServerlessV2ScalingConfiguration", {
            "MinCapacity": 0.5,  # 最小キャパシティ (ACU)
            "MaxCapacity": 8.0    # 最大キャパシティ (ACU)
        })
        
        # ServerlessV2エンジンモードに変更
        cfn_db_cluster.add_property_override("EngineMode", "provisioned")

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
            desired_count=2,
            assign_public_ip=True,
            listener_port=80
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
            removal_policy=RemovalPolicy.DESTROY,  # 開発環境用
            auto_delete_objects=True,              # 開発環境用
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL
        )

        # CloudFront ディストリビューション
        distribution = cloudfront.Distribution(self, "TodoDistribution",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3Origin(website_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD
            ),
            additional_behaviors={
                "/api/*": cloudfront.BehaviorOptions(
                    origin=origins.LoadBalancerV2Origin(fargate_service.load_balancer),
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                    origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL
                )
            }
        )

        # API Gateway の作成
        api = apigw.RestApi(self, "TodoApi",
            deploy_options=apigw.StageOptions(
                stage_name="dev"
            )
        )
        
        # ALBとの統合
        alb_integration = apigw.HttpIntegration(
            f"http://{fargate_service.load_balancer.load_balancer_dns_name}/{{proxy}}",
            http_method="ANY",
            options=apigw.IntegrationOptions(
                request_parameters={
                    "integration.request.path.proxy": "method.request.path.proxy"
                },
                integration_responses=[apigw.IntegrationResponse(status_code="200")]
            )
        )
        
        # プロキシリソースを追加
        proxy_resource = api.root.add_resource("{proxy+}")
        proxy_resource.add_method("ANY", alb_integration,
            method_responses=[
                apigw.MethodResponse(
                    status_code="200",
                    response_models={
                        "application/json": apigw.Model.EMPTY_MODEL
                    }
                )
            ],
            request_parameters={
                "method.request.path.proxy": True
            }
        )
        
        # ルートリソースのGETメソッドも追加（ヘルスチェック用）
        root_integration = apigw.HttpIntegration(
            f"http://{fargate_service.load_balancer.load_balancer_dns_name}/",
            http_method="GET",
            options=apigw.IntegrationOptions(
                integration_responses=[apigw.IntegrationResponse(status_code="200")]
            )
        )
        
        api.root.add_method("GET", root_integration,
            method_responses=[
                apigw.MethodResponse(
                    status_code="200",
                    response_models={
                        "application/json": apigw.Model.EMPTY_MODEL
                    }
                )
            ]
        )

        # 出力
        CfnOutput(self, "WebsiteBucketName", value=website_bucket.bucket_name)
        CfnOutput(self, "CloudFrontURL", value=f"https://{distribution.distribution_domain_name}")
        CfnOutput(self, "LoadBalancerDNS", value=fargate_service.load_balancer.load_balancer_dns_name)
        CfnOutput(self, "ApiGatewayURL", value=api.url)
        CfnOutput(self, "DBEndpoint", value=db_cluster.cluster_endpoint.hostname)