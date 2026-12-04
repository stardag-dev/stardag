import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecr from "aws-cdk-lib/aws-ecr";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import { Construct } from "constructs";
import { StardagConfig } from "./config";
import { intEnv, numEnv } from "./env";
import { StardagVpc } from "./constructs/vpc";
import { StardagDatabase } from "./constructs/database";
import { StardagCognito } from "./constructs/cognito";
import { StardagDns } from "./constructs/dns";
import { StardagSes } from "./constructs/ses";

export interface FoundationStackProps extends cdk.StackProps {
  config: StardagConfig;
}

/**
 * Foundation Stack - Core infrastructure that must be deployed first
 *
 * Contains:
 * - VPC with public/private/isolated subnets
 * - Aurora Serverless PostgreSQL database
 * - Cognito User Pool for authentication
 * - ECR Repository for API container images
 * - DNS & SSL certificates (if custom domain configured)
 */
export class FoundationStack extends cdk.Stack {
  // Networking
  public readonly vpc: ec2.IVpc;
  /** NAT gateways in the VPC; 0 means private subnets have no egress. */
  public readonly natGateways: number;

  // Database
  public readonly dbClusterEndpoint: string;
  public readonly dbPort: number;
  public readonly dbName: string;
  public readonly dbServiceSecret: secretsmanager.ISecret;
  public readonly dbAdminSecret: secretsmanager.ISecret;
  public readonly dbSecurityGroup: ec2.ISecurityGroup;

  // Authentication
  public readonly cognitoIssuerUrl: string;
  public readonly cognitoClientId: string;
  public readonly cognitoDomain: string;

  // Container Registry
  public readonly ecrRepository: ecr.IRepository;

  // DNS (optional, only if custom domain configured)
  public readonly dns?: StardagDns;

  // SES (optional, only if custom domain configured)
  public readonly ses?: StardagSes;

  constructor(scope: Construct, id: string, props: FoundationStackProps) {
    super(scope, id, props);

    const { config } = props;

    // =============================================================
    // VPC
    // =============================================================
    // STARDAG_NAT_GATEWAYS=0 removes the NAT gateway (the largest fixed
    // network cost); the API then runs in the public subnets, see
    // api-stack.ts and README "Cost and sizing settings".
    const vpcConstruct = new StardagVpc(this, "Vpc", {
      maxAzs: 2,
      natGateways: intEnv("STARDAG_NAT_GATEWAYS", 1),
    });
    this.vpc = vpcConstruct.vpc;
    this.natGateways = vpcConstruct.natGateways;

    // Keep exporting the "Private" group's subnet ids whether or not the
    // API stack currently uses them. Otherwise moving the API task between
    // subnet groups drops these exports while the deployed API stack still
    // imports them, and CloudFormation refuses the foundation update.
    for (const subnet of this.vpc.selectSubnets({
      subnetGroupName: StardagVpc.PRIVATE_GROUP_NAME,
    }).subnets) {
      this.exportValue(subnet.subnetId);
    }

    // =============================================================
    // Database
    // =============================================================
    const dbMinAcu = numEnv("STARDAG_DB_MIN_ACU", 0.5);
    const dbMaxAcu = numEnv("STARDAG_DB_MAX_ACU", 4);
    if (dbMaxAcu < dbMinAcu) {
      throw new Error(
        `STARDAG_DB_MAX_ACU (${dbMaxAcu}) must be >= ` +
          `STARDAG_DB_MIN_ACU (${dbMinAcu})`,
      );
    }
    const rawAutoPause = process.env.STARDAG_DB_AUTO_PAUSE_MINUTES?.trim();
    const rawIdleTimeout = process.env.STARDAG_DB_IDLE_SESSION_TIMEOUT_SECONDS?.trim();
    const database = new StardagDatabase(this, "Database", {
      vpc: this.vpc,
      databaseName: "stardag",
      minCapacity: dbMinAcu,
      maxCapacity: dbMaxAcu,
      autoPauseMinutes: rawAutoPause
        ? intEnv("STARDAG_DB_AUTO_PAUSE_MINUTES", 0)
        : undefined,
      idleSessionTimeoutSeconds: rawIdleTimeout
        ? intEnv("STARDAG_DB_IDLE_SESSION_TIMEOUT_SECONDS", 0)
        : undefined,
    });

    this.dbClusterEndpoint = database.cluster.clusterEndpoint.hostname;
    this.dbPort = database.cluster.clusterEndpoint.port;
    this.dbName = "stardag";
    this.dbServiceSecret = database.serviceSecret;
    this.dbAdminSecret = database.adminSecret;
    this.dbSecurityGroup = database.securityGroup;

    // =============================================================
    // Cognito
    // =============================================================
    const cognito = new StardagCognito(this, "Cognito", {
      uiDomain: config.uiDomain,
      googleClientId: config.googleClientId,
      googleClientSecret: config.googleClientSecret,
      domainPrefix: "stardag",
      allowSelfSignUp: config.allowSelfSignUp,
    });

    this.cognitoIssuerUrl = cognito.issuerUrl;
    this.cognitoClientId = cognito.userPoolClient.userPoolClientId;
    this.cognitoDomain = `stardag.auth.${this.region}.amazoncognito.com`;

    // =============================================================
    // ECR Repository
    // =============================================================
    const repository = new ecr.Repository(this, "ApiRepository", {
      repositoryName: "stardag-api",
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      emptyOnDelete: true,
      lifecycleRules: [
        {
          maxImageCount: 10,
          description: "Keep only 10 most recent images",
        },
      ],
    });
    this.ecrRepository = repository;

    // =============================================================
    // DNS & Certificates (only for real domains)
    // =============================================================
    if (config.domainName && !config.domainName.includes("example.com")) {
      this.dns = new StardagDns(this, "Dns", {
        domainName: config.domainName,
        apiSubdomain: config.apiSubdomain,
        uiSubdomain: config.uiSubdomain,
      });

      // =============================================================
      // SES Email Identity (opt-in, requires DNS for DKIM records)
      // Enable with SES_ENABLED=true in .env.deploy
      // =============================================================
      if (config.sesEnabled) {
        this.ses = new StardagSes(this, "Ses", {
          domainName: config.domainName,
          hostedZone: this.dns.hostedZone,
        });
      }
    }

    // =============================================================
    // Outputs (Note: Cognito construct already exports its own outputs)
    // =============================================================
    new cdk.CfnOutput(this, "EcrRepositoryUri", {
      value: repository.repositoryUri,
      description: "ECR Repository URI - push API image here",
      exportName: "StardagEcrRepositoryUri",
    });

    new cdk.CfnOutput(this, "DatabaseEndpoint", {
      value: this.dbClusterEndpoint,
      description: "Database cluster endpoint",
      exportName: "StardagDatabaseEndpoint",
    });
  }
}
