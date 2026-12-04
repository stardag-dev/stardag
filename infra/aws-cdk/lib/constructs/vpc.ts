import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import { Construct } from "constructs";

export interface StardagVpcProps {
  /**
   * Number of Availability Zones to use.
   * @default 2
   */
  maxAzs?: number;

  /**
   * Number of NAT Gateways.
   *
   * With 0 there is no outbound route from the "Private" subnet group, so
   * the group is created as isolated. It keeps its name, position and CIDR
   * mask, so switching between 0 and >0 never renumbers any subnet (the
   * database's isolated subnets come after it). Workloads that need
   * outbound access (the API task, the migrations task) must then run in
   * the public subnets with a public IP.
   * @default 1 (cost optimization for MVP)
   */
  natGateways?: number;
}

export class StardagVpc extends Construct {
  public readonly vpc: ec2.Vpc;
  public readonly natGateways: number;

  /** Name of the subnet group the API task runs in when it has a NAT route. */
  public static readonly PRIVATE_GROUP_NAME = "Private";

  constructor(scope: Construct, id: string, props: StardagVpcProps = {}) {
    super(scope, id);

    const { maxAzs = 2, natGateways = 1 } = props;
    if (!Number.isInteger(natGateways) || natGateways < 0 || natGateways > maxAzs) {
      throw new Error(
        `natGateways (${natGateways}) must be an integer between 0 and maxAzs (${maxAzs})`,
      );
    }
    this.natGateways = natGateways;

    // Create VPC with public and private subnets
    this.vpc = new ec2.Vpc(this, "Vpc", {
      maxAzs,
      natGateways,

      subnetConfiguration: [
        {
          name: "Public",
          subnetType: ec2.SubnetType.PUBLIC,
          cidrMask: 24,
        },
        {
          name: StardagVpc.PRIVATE_GROUP_NAME,
          subnetType:
            natGateways > 0
              ? ec2.SubnetType.PRIVATE_WITH_EGRESS
              : ec2.SubnetType.PRIVATE_ISOLATED,
          cidrMask: 24,
        },
        {
          name: "Isolated",
          subnetType: ec2.SubnetType.PRIVATE_ISOLATED,
          cidrMask: 24,
        },
      ],

      // Enable DNS support for RDS
      enableDnsHostnames: true,
      enableDnsSupport: true,
    });

    // Add VPC flow logs for debugging (optional, can be removed for cost savings)
    this.vpc.addFlowLog("FlowLog", {
      destination: ec2.FlowLogDestination.toCloudWatchLogs(),
      trafficType: ec2.FlowLogTrafficType.REJECT,
    });

    // Output VPC ID
    new cdk.CfnOutput(this, "VpcId", {
      value: this.vpc.vpcId,
      description: "VPC ID",
    });
  }
}
