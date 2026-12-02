// network.bicepparam -- deployed to the VNet's resource group
//
// Step parameters for network.bicep. Every value comes from ../environment.json
// (the environment's single source of truth) or from environment variables
// provision.sh sets: LZ_NAMESPACE (landing-zone namespace, kept out of the
// repo), DEPLOYED_FROM (git commit).
// Identical in deployment/test/params and deployment/prod/params.

using '../../../infrastructure/bicep/network.bicep'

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
param instance = env.instance
param vnetName = ids.vnetName
// The address ranges are kept out of the public repo too: provision.sh sets
// the five subnet ranges (derived from VNET_ADDRESS_SPACE) and
// ISOLATED_ADDRESS_PREFIXES (comma-separated).
var isolated = readEnvironmentVariable('ISOLATED_ADDRESS_PREFIXES', '')
param subnetPrefixes = {
  bastion: readEnvironmentVariable('SUBNET_BASTION_PREFIX', '')
  privateEndpoint: readEnvironmentVariable('SUBNET_PE_PREFIX', '')
  intake: readEnvironmentVariable('SUBNET_INTAKE_PREFIX', '')
  containerApps: readEnvironmentVariable('SUBNET_CAE_PREFIX', '')
  orchestrator: readEnvironmentVariable('SUBNET_ORCH_PREFIX', '')
}
param isolatedAddressPrefixes = empty(isolated) ? [] : split(isolated, ',')

param costCenter = env.tags.costCenter
param owner = env.tags.owner
param dataClassification = env.tags.dataClassification
param deployedFrom = readEnvironmentVariable('DEPLOYED_FROM', '')
