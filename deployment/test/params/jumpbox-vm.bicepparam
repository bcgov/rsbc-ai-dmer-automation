// jumpbox-vm.bicepparam -- the jump box VM only
//
// Step parameters for jumpbox.bicep. Every value comes from ../environment.json
// (the environment's single source of truth) or from environment variables
// provision.sh sets: LZ_NAMESPACE (landing-zone namespace, kept out of the
// repo), DEPLOYED_FROM (git commit),
// JUMPBOX_ADMIN_PASSWORD (prompted by provision.sh, set only for this step,
// never written anywhere).
// Identical in deployment/test/params and deployment/prod/params.

using '../../../infrastructure/bicep/jumpbox.bicep'

import { environmentIds } from '../../../infrastructure/bicep/modules/shared/environment.bicep'

// Kept out of the public repo, set by provision.sh: AZURE_SUBSCRIPTION_ID
// (looked up from the subscription name), MERCURY_BASE_URL (the Mercury
// adapter root) and AI_HUB_ENDPOINT. The Mercury paths are DEV's.
var mercuryBaseUrl = readEnvironmentVariable('MERCURY_BASE_URL', '')
var env = union(loadJsonContent('../environment.json'), {
  subscriptionId: readEnvironmentVariable('AZURE_SUBSCRIPTION_ID', '')
  mercury: {
    authTokenUrl: '${mercuryBaseUrl}/Authentication/token'
    dmersUrl: '${mercuryBaseUrl}/Dmers'
    driversUrl: '${mercuryBaseUrl}/drivers'
    writeBaseUrl: mercuryBaseUrl
  }
  openAi: {
    endpoint: readEnvironmentVariable('AI_HUB_ENDPOINT', '')
  }
})
var ids = environmentIds(env, readEnvironmentVariable('LZ_NAMESPACE'))

param environment = env.environment
param location = env.location
param vmName = env.jumpbox.vmName
param bastionName = env.jumpbox.bastionName
param vmSize = env.jumpbox.vmSize
param vmSubnetId = ids.subnetIds.privateEndpoint
param vnetResourceGroupName = ids.vnetResourceGroup
param vnetName = ids.vnetName
param bastionSubnetId = ids.subnetIds.bastion
// Kept out of the public repo: set by provision.sh from JUMPBOX_ADMIN_USERNAME.
param adminUsername = readEnvironmentVariable('JUMPBOX_ADMIN_USERNAME', '')
param serviceBusNamespaceName = ids.serviceBusName
param serviceBusResourceGroupName = env.resourceGroup
param deployBastion = false
param deployVm = true
param adminPassword = readEnvironmentVariable('JUMPBOX_ADMIN_PASSWORD', '')

param costCenter = env.tags.costCenter
param owner = env.tags.owner
param dataClassification = env.tags.dataClassification
param deployedFrom = readEnvironmentVariable('DEPLOYED_FROM', '')
