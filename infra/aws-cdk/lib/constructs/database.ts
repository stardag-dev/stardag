import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as rds from "aws-cdk-lib/aws-rds";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import { Construct } from "constructs";

export interface StardagDatabaseProps {
  /**
   * VPC to deploy the database in
   */
  vpc: ec2.IVpc;

  /**
   * Database name
   * @default "stardag"
   */
  databaseName?: string;

  /**
   * Minimum ACU for Aurora Serverless v2. 0 lets the instance pause when
   * no client is connected (see autoPauseMinutes); the next connection
   * then waits for it to resume (about 15 s).
   * @default 0.5
   */
  minCapacity?: number;

  /**
   * With minCapacity 0: minutes without connections before the instance
   * pauses (AWS allows 5 to 1440). Ignored otherwise.
   * @default AWS default (5 minutes)
   */
  autoPauseMinutes?: number;

  /**
   * Postgres `idle_session_timeout`, in seconds: the server closes client
   * sessions idle (outside a transaction) for longer. Set it when using
   * minCapacity 0, since a connection pool that keeps idle connections
   * open otherwise prevents the instance from ever pausing. Creates a DB
   * (instance) parameter group for the writer, since this parameter is
   * instance-level in Aurora PostgreSQL; unset keeps the engine default.
   * @default unset (no timeout, default parameter group)
   */
  idleSessionTimeoutSeconds?: number;

  /**
   * Name of the VPC subnet group to place the database in.
   * @default "Isolated"
   */
  subnetGroupName?: string;

  /**
   * Maximum ACU for Aurora Serverless v2
   * @default 4
   */
  maxCapacity?: number;
}

export class StardagDatabase extends Construct {
  public readonly cluster: rds.DatabaseCluster;
  public readonly adminSecret: secretsmanager.ISecret;
  public readonly serviceSecret: secretsmanager.ISecret;
  public readonly readonlySecret: secretsmanager.ISecret;
  public readonly securityGroup: ec2.SecurityGroup;

  constructor(scope: Construct, id: string, props: StardagDatabaseProps) {
    super(scope, id);

    const {
      vpc,
      databaseName = "stardag",
      minCapacity = 0.5,
      maxCapacity = 4,
      autoPauseMinutes,
      idleSessionTimeoutSeconds,
      subnetGroupName = "Isolated",
    } = props;

    if (autoPauseMinutes !== undefined) {
      if (minCapacity !== 0) {
        throw new Error(
          `autoPauseMinutes (${autoPauseMinutes}) only applies with minCapacity 0 ` +
            `(got ${minCapacity})`,
        );
      }
      if (
        !Number.isInteger(autoPauseMinutes) ||
        autoPauseMinutes < 5 ||
        autoPauseMinutes > 1440
      ) {
        throw new Error(
          `autoPauseMinutes (${autoPauseMinutes}) must be an integer from 5 to 1440`,
        );
      }
    }
    if (
      idleSessionTimeoutSeconds !== undefined &&
      (!Number.isInteger(idleSessionTimeoutSeconds) ||
        idleSessionTimeoutSeconds < 1 ||
        // The parameter is a 32-bit int of milliseconds.
        idleSessionTimeoutSeconds > 2147483)
    ) {
      throw new Error(
        `idleSessionTimeoutSeconds (${idleSessionTimeoutSeconds}) must be an integer from 1 to 2147483`,
      );
    }
    if (minCapacity === 0 && idleSessionTimeoutSeconds === undefined) {
      cdk.Annotations.of(this).addWarningV2(
        "@stardag/database:minCapacityZeroWithoutIdleTimeout",
        "minCapacity is 0 but no idle session timeout is set: a client " +
          "connection pool that keeps idle connections open (as the API's " +
          "does) prevents the database from ever pausing. Set " +
          "STARDAG_DB_IDLE_SESSION_TIMEOUT_SECONDS.",
      );
    }

    // Security group for the database
    this.securityGroup = new ec2.SecurityGroup(this, "DbSecurityGroup", {
      vpc,
      description: "Security group for Stardag Aurora database",
      allowAllOutbound: false,
    });

    // Create the admin credentials secret (used for migrations)
    this.adminSecret = new secretsmanager.Secret(this, "AdminSecret", {
      secretName: "stardag/db/admin",
      description: "Stardag database admin credentials",
      generateSecretString: {
        secretStringTemplate: JSON.stringify({ username: "stardag_admin" }),
        generateStringKey: "password",
        excludePunctuation: true,
        passwordLength: 32,
      },
    });

    // Create the service credentials secret (used by the API at runtime)
    this.serviceSecret = new secretsmanager.Secret(this, "ServiceSecret", {
      secretName: "stardag/db/service",
      description: "Stardag database service credentials",
      generateSecretString: {
        secretStringTemplate: JSON.stringify({ username: "stardag_service" }),
        generateStringKey: "password",
        excludePunctuation: true,
        passwordLength: 32,
      },
    });

    // Create the readonly credentials secret (used for ad-hoc queries)
    this.readonlySecret = new secretsmanager.Secret(this, "ReadonlySecret", {
      secretName: "stardag/db/readonly",
      description: "Stardag database readonly credentials",
      generateSecretString: {
        secretStringTemplate: JSON.stringify({ username: "stardag_readonly" }),
        generateStringKey: "password",
        excludePunctuation: true,
        passwordLength: 32,
      },
    });

    // Create Aurora Serverless v2 cluster
    const engine = rds.DatabaseClusterEngine.auroraPostgres({
      version: rds.AuroraPostgresEngineVersion.VER_16_4,
    });
    const parameterGroup =
      idleSessionTimeoutSeconds !== undefined
        ? new rds.ParameterGroup(this, "InstanceParameters", {
            engine,
            description: "Stardag Aurora instance parameters",
            parameters: {
              // Postgres takes milliseconds.
              idle_session_timeout: String(idleSessionTimeoutSeconds * 1000),
            },
          })
        : undefined;

    this.cluster = new rds.DatabaseCluster(this, "Cluster", {
      engine,

      credentials: rds.Credentials.fromSecret(this.adminSecret),
      defaultDatabaseName: databaseName,

      serverlessV2MinCapacity: minCapacity,
      serverlessV2MaxCapacity: maxCapacity,
      ...(autoPauseMinutes !== undefined
        ? { serverlessV2AutoPauseDuration: cdk.Duration.minutes(autoPauseMinutes) }
        : {}),

      writer: rds.ClusterInstance.serverlessV2("Writer", {
        publiclyAccessible: false,
        ...(parameterGroup ? { parameterGroup } : {}),
      }),

      vpc,
      // By group name, not type: with no NAT gateways the VPC has two
      // isolated groups, and a type selection would take both.
      vpcSubnets: {
        subnetGroupName,
      },
      securityGroups: [this.securityGroup],

      // Backup and maintenance
      backup: {
        retention: cdk.Duration.days(7),
      },

      // Deletion protection (disable for dev if needed)
      deletionProtection: false, // Set to true for production
      removalPolicy: cdk.RemovalPolicy.SNAPSHOT,

      // Storage encryption
      storageEncrypted: true,
    });

    // Outputs
    new cdk.CfnOutput(this, "ClusterEndpoint", {
      value: this.cluster.clusterEndpoint.hostname,
      description: "Aurora cluster endpoint",
    });

    new cdk.CfnOutput(this, "ClusterPort", {
      value: this.cluster.clusterEndpoint.port.toString(),
      description: "Aurora cluster port",
    });

    new cdk.CfnOutput(this, "AdminSecretArn", {
      value: this.adminSecret.secretArn,
      description: "Admin credentials secret ARN (for migrations)",
    });

    new cdk.CfnOutput(this, "ServiceSecretArn", {
      value: this.serviceSecret.secretArn,
      description: "Service credentials secret ARN (for API runtime)",
    });

    new cdk.CfnOutput(this, "ReadonlySecretArn", {
      value: this.readonlySecret.secretArn,
      description: "Readonly credentials secret ARN (for ad-hoc queries)",
    });
  }

  /**
   * Allow inbound connections from a security group
   */
  allowFrom(securityGroup: ec2.ISecurityGroup, description: string): void {
    this.securityGroup.addIngressRule(securityGroup, ec2.Port.tcp(5432), description);
  }
}
