// network.bicep
//
// Purpose: an environment's subnets and their NSGs, inside the platform-
// provided spoke VNet. Deployed scoped to the VNet's own resource group
// (<namespace>-<env>-networking), like subscription.bicep's private-endpoint
// subnet. The VNet, its /24, peering to the vWAN hub and DNS servers are the
// platform's (policy denies changing them).
//
// Layout mirrors DEV exactly (decided 2026-11-30):
//
//   AzureBastionSubnet                  /26  Bastion
//   snet-rsbc-dmer-pe-<env>-<inst>      /27  private endpoints + jump box NIC
//   snet-rsbc-dmer-intake-processor-<env> /27  intake Function App (VNet integration)
//   snet-rsbc-dmer-cae-<env>            /26  Container Apps environment
//   snet-rsbc-dmer-orchestrator-<env>   /26  workflow, driver, reliability Function Apps
//
// Every subnet is created with its own NSG attached (policy
// Deny-Subnet-Without-Nsg). Differences from DEV, both deliberate:
//   - each subnet has its own NSG (DEV's intake subnet borrows a misnamed NSG
//     from the legacy RG that allows any inbound 443);
//   - isolation from the other environments (TEST and PROD must not reach,
//     or be reached from, DEV or each other): every NSG denies inbound and
//     outbound traffic to `isolatedAddressPrefixes`, and NSG policies are
//     enabled on the private-endpoint subnet so the rules also apply to
//     private endpoints (DEV has them Disabled). The hub firewall is the
//     platform's control; these rules are ours.
//
// Subnets are created one after another: Azure rejects concurrent updates to
// the same VNet.

targetScope = 'resourceGroup'

import { buildProvenanceTags, buildTags } from 'modules/shared/tags.bicep'

@description('Environment short name: test or prod (dev also works).')
@allowed([
  'dev'
  'test'
  'prod'
])
param environment string

@description('Azure region of the NSGs (the VNet\'s region).')
param location string = resourceGroup().location

@description('Instance suffix used by the private-endpoint subnet and its NSG, as in DEV.')
param instance string = '001'

@description('Name of the existing platform-provided spoke VNet, e.g. <namespace>-test-vwan-spoke.')
param vnetName string

@description('Subnet prefixes inside the VNet\'s /24: { bastion, privateEndpoint, intake, containerApps, orchestrator }.')
param subnetPrefixes object

@description('Address ranges of the environments this one must be isolated from (e.g. DEV and PROD for TEST). Empty: no isolation rules.')
param isolatedAddressPrefixes array = []

@description('Cost centre tag.')
param costCenter string = 'RSBC'

@description('Owner tag.')
param owner string = 'RSBC-DMER'

@description('Data classification tag.')
param dataClassification string = 'protected-b'

@description('Git commit the deployment is made from (tag deployedFrom).')
param deployedFrom string = ''

var tags = union(
  buildTags(environment, 'network', costCenter, owner, dataClassification),
  buildProvenanceTags(deployedFrom)
)

var isolate = !empty(isolatedAddressPrefixes)

// Deny traffic to and from the other environments, ahead of every allow rule.
var isolationRules = isolate
  ? [
      {
        name: 'Deny-Inbound-From-Other-Environments'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Deny'
          protocol: '*'
          sourceAddressPrefixes: isolatedAddressPrefixes
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '*'
        }
      }
      {
        name: 'Deny-Outbound-To-Other-Environments'
        properties: {
          priority: 100
          direction: 'Outbound'
          access: 'Deny'
          protocol: '*'
          sourceAddressPrefix: '*'
          sourcePortRange: '*'
          destinationAddressPrefixes: isolatedAddressPrefixes
          destinationPortRange: '*'
        }
      }
    ]
  : []

// The rule set Azure Bastion requires (same as DEV's Bastion NSG).
var bastionRules = [
  {
    name: 'AllowHttpsInbound'
    properties: {
      priority: 120
      direction: 'Inbound'
      access: 'Allow'
      protocol: 'Tcp'
      sourceAddressPrefix: 'Internet'
      sourcePortRange: '*'
      destinationAddressPrefix: '*'
      destinationPortRange: '443'
    }
  }
  {
    name: 'AllowGatewayManagerInbound'
    properties: {
      priority: 130
      direction: 'Inbound'
      access: 'Allow'
      protocol: 'Tcp'
      sourceAddressPrefix: 'GatewayManager'
      sourcePortRange: '*'
      destinationAddressPrefix: '*'
      destinationPortRange: '443'
    }
  }
  {
    name: 'AllowAzureLoadBalancerInbound'
    properties: {
      priority: 140
      direction: 'Inbound'
      access: 'Allow'
      protocol: 'Tcp'
      sourceAddressPrefix: 'AzureLoadBalancer'
      sourcePortRange: '*'
      destinationAddressPrefix: '*'
      destinationPortRange: '443'
    }
  }
  {
    name: 'AllowBastionHostCommunicationInbound'
    properties: {
      priority: 150
      direction: 'Inbound'
      access: 'Allow'
      protocol: '*'
      sourceAddressPrefix: 'VirtualNetwork'
      sourcePortRange: '*'
      destinationAddressPrefix: 'VirtualNetwork'
      destinationPortRanges: [
        '8080'
        '5701'
      ]
    }
  }
  {
    name: 'AllowSshRdpOutbound'
    properties: {
      priority: 110
      direction: 'Outbound'
      access: 'Allow'
      protocol: '*'
      sourceAddressPrefix: '*'
      sourcePortRange: '*'
      destinationAddressPrefix: 'VirtualNetwork'
      destinationPortRanges: [
        '22'
        '3389'
      ]
    }
  }
  {
    name: 'AllowAzureCloudOutbound'
    properties: {
      priority: 120
      direction: 'Outbound'
      access: 'Allow'
      protocol: 'Tcp'
      sourceAddressPrefix: '*'
      sourcePortRange: '*'
      destinationAddressPrefix: 'AzureCloud'
      destinationPortRange: '443'
    }
  }
  {
    name: 'AllowBastionCommunicationOutbound'
    properties: {
      priority: 130
      direction: 'Outbound'
      access: 'Allow'
      protocol: '*'
      sourceAddressPrefix: 'VirtualNetwork'
      sourcePortRange: '*'
      destinationAddressPrefix: 'VirtualNetwork'
      destinationPortRanges: [
        '8080'
        '5701'
      ]
    }
  }
  {
    name: 'AllowHttpOutbound'
    properties: {
      priority: 140
      direction: 'Outbound'
      access: 'Allow'
      protocol: '*'
      sourceAddressPrefix: '*'
      sourcePortRange: '*'
      destinationAddressPrefix: 'Internet'
      destinationPortRange: '80'
    }
  }
]

var names = {
  bastion: {
    subnet: 'AzureBastionSubnet'
    nsg: 'nsg-rsbc-dmer-bastion-${environment}'
  }
  privateEndpoint: {
    subnet: 'snet-rsbc-dmer-pe-${environment}-${instance}'
    nsg: 'nsg-rsbc-dmer-pe-${environment}-${instance}'
  }
  intake: {
    subnet: 'snet-rsbc-dmer-intake-processor-${environment}'
    nsg: 'nsg-rsbc-dmer-intake-processor-${environment}'
  }
  containerApps: {
    subnet: 'snet-rsbc-dmer-cae-${environment}'
    nsg: 'nsg-rsbc-dmer-cae-${environment}'
  }
  orchestrator: {
    subnet: 'snet-rsbc-dmer-orchestrator-${environment}'
    nsg: 'nsg-rsbc-dmer-orchestrator-${environment}'
  }
}

// --- NSGs -------------------------------------------------------------------
module bastionNsg 'modules/networking/network-security-group.bicep' = {
  name: '${deployment().name}-nsg-bastion'
  params: {
    name: names.bastion.nsg
    location: location
    tags: tags
    securityRules: concat(isolationRules, bastionRules)
  }
}

module privateEndpointNsg 'modules/networking/network-security-group.bicep' = {
  name: '${deployment().name}-nsg-pe'
  params: {
    name: names.privateEndpoint.nsg
    location: location
    tags: tags
    securityRules: isolationRules
  }
}

module intakeNsg 'modules/networking/network-security-group.bicep' = {
  name: '${deployment().name}-nsg-intake'
  params: {
    name: names.intake.nsg
    location: location
    tags: tags
    securityRules: isolationRules
  }
}

module containerAppsNsg 'modules/networking/network-security-group.bicep' = {
  name: '${deployment().name}-nsg-cae'
  params: {
    name: names.containerApps.nsg
    location: location
    tags: tags
    securityRules: isolationRules
  }
}

module orchestratorNsg 'modules/networking/network-security-group.bicep' = {
  name: '${deployment().name}-nsg-orch'
  params: {
    name: names.orchestrator.nsg
    location: location
    tags: tags
    securityRules: isolationRules
  }
}

// --- Subnets, one at a time ---------------------------------------------------
module bastionSubnet 'modules/networking/subnet.bicep' = {
  name: '${deployment().name}-snet-bastion'
  params: {
    vnetName: vnetName
    name: names.bastion.subnet
    addressPrefix: subnetPrefixes.bastion
    networkSecurityGroupId: bastionNsg.outputs.id
    defaultOutboundAccess: false
  }
}

module privateEndpointSubnet 'modules/networking/subnet.bicep' = {
  name: '${deployment().name}-snet-pe'
  params: {
    vnetName: vnetName
    name: names.privateEndpoint.subnet
    addressPrefix: subnetPrefixes.privateEndpoint
    networkSecurityGroupId: privateEndpointNsg.outputs.id
    serviceEndpoints: [
      'Microsoft.Storage'
    ]
    privateEndpointNetworkPolicies: isolate ? 'NetworkSecurityGroupEnabled' : 'Disabled'
  }
  dependsOn: [
    bastionSubnet
  ]
}

module intakeSubnet 'modules/networking/subnet.bicep' = {
  name: '${deployment().name}-snet-intake'
  params: {
    vnetName: vnetName
    name: names.intake.subnet
    addressPrefix: subnetPrefixes.intake
    networkSecurityGroupId: intakeNsg.outputs.id
    delegation: 'Microsoft.App/environments'
    serviceEndpoints: [
      'Microsoft.Storage'
    ]
    defaultOutboundAccess: false
  }
  dependsOn: [
    privateEndpointSubnet
  ]
}

module containerAppsSubnet 'modules/networking/subnet.bicep' = {
  name: '${deployment().name}-snet-cae'
  params: {
    vnetName: vnetName
    name: names.containerApps.subnet
    addressPrefix: subnetPrefixes.containerApps
    networkSecurityGroupId: containerAppsNsg.outputs.id
    delegation: 'Microsoft.App/environments'
    serviceEndpoints: [
      'Microsoft.Storage'
    ]
    defaultOutboundAccess: false
  }
  dependsOn: [
    intakeSubnet
  ]
}

module orchestratorSubnet 'modules/networking/subnet.bicep' = {
  name: '${deployment().name}-snet-orch'
  params: {
    vnetName: vnetName
    name: names.orchestrator.subnet
    addressPrefix: subnetPrefixes.orchestrator
    networkSecurityGroupId: orchestratorNsg.outputs.id
    delegation: 'Microsoft.App/environments'
    serviceEndpoints: [
      'Microsoft.Storage'
    ]
    defaultOutboundAccess: false
  }
  dependsOn: [
    containerAppsSubnet
  ]
}

@description('Resource ID of AzureBastionSubnet.')
output bastionSubnetId string = bastionSubnet.outputs.id

@description('Resource ID of the private-endpoint subnet (also the jump box\'s subnet, as in DEV).')
output privateEndpointSubnetId string = privateEndpointSubnet.outputs.id

@description('Resource ID of the intake Function App\'s integration subnet.')
output intakeSubnetId string = intakeSubnet.outputs.id

@description('Resource ID of the Container Apps environment\'s subnet.')
output containerAppsSubnetId string = containerAppsSubnet.outputs.id

@description('Resource ID of the orchestrators\' integration subnet (workflow, driver, reliability).')
output orchestratorSubnetId string = orchestratorSubnet.outputs.id
