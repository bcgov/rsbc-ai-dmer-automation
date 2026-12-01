// container-apps-env.bicep
//
// Purpose: the environment's Container Apps environment,
// cae-rsbc-dmer-shared-<env>-<inst>, through
// modules/compute/container-apps-environment.bicep: internal (no public
// IP), Consumption workload profile, in the delegated CAE subnet, logs to
// the environment's Log Analytics workspace. Same as DEV's
// cae-rsbc-dmer-shared-dev-001, which was deployed from the module on its
// own (no parameter file).
//
// The subnet and internal mode are fixed at creation.

targetScope = 'resourceGroup'

import { resourceName } from 'modules/shared/naming.bicep'
import { buildProvenanceTags, buildTags } from 'modules/shared/tags.bicep'

@description('Environment short name.')
@allowed([
  'dev'
  'test'
  'prod'
])
param environment string

@description('Azure region.')
param location string = resourceGroup().location

@description('Instance suffix.')
param instance string = '001'

@description('Resource ID of the CAE subnet (network.bicep output containerAppsSubnetId).')
param infrastructureSubnetId string

@description('Resource ID of the Log Analytics workspace (log-analytics.bicep output id).')
param logAnalyticsWorkspaceId string

@description('Zone redundancy (DEV: false). Fixed at creation.')
param zoneRedundant bool = false

@description('Cost centre tag.')
param costCenter string = 'RSBC'

@description('Owner tag.')
param owner string = 'RSBC-DMER'

@description('Data classification tag.')
param dataClassification string = 'protected-b'

@description('Git commit the deployment is made from (tag deployedFrom).')
param deployedFrom string = ''

module environmentModule 'modules/compute/container-apps-environment.bicep' = {
  name: '${deployment().name}-cae'
  params: {
    name: resourceName('cae', 'shared', environment, instance)
    location: location
    tags: union(
      buildTags(environment, 'shared', costCenter, owner, dataClassification),
      buildProvenanceTags(deployedFrom)
    )
    infrastructureSubnetId: infrastructureSubnetId
    logAnalyticsWorkspaceId: logAnalyticsWorkspaceId
    zoneRedundant: zoneRedundant
  }
}

@description('Resource ID of the environment (main.bicep\'s containerAppsEnvironmentId).')
output id string = environmentModule.outputs.id

@description('Name of the environment.')
output name string = environmentModule.outputs.name

@description('Static internal IP of the environment.')
output staticIp string = environmentModule.outputs.staticIp
