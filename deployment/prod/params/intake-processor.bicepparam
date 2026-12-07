// intake-processor.bicepparam
//
// Step parameters for intake-processor.bicep. Every value comes from ../environment.json
// (the environment's single source of truth) or from environment variables
// provision.sh sets: LZ_NAMESPACE (landing-zone namespace, kept out of the
// repo), DEPLOYED_FROM (git commit),
// TRIGGERS_ENABLED ('true' switches the triggers on, after code deploy and
// smoke tests; default: environment.json functionApps.triggersEnabled).
// Identical in deployment/test/params and deployment/prod/params.

using '../../../infrastructure/bicep/intake-processor.bicep'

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
var triggersOverride = readEnvironmentVariable('TRIGGERS_ENABLED', 'unset')
var triggersEnabled = triggersOverride == 'unset' ? env.functionApps.triggersEnabled : triggersOverride == 'true'

param environment = env.environment
param location = env.location
param publicNetworkAccess = env.functionApps.publicNetworkAccess
param basicPublishingCredentialsEnabled = env.functionApps.basicPublishingCredentialsEnabled
param pythonVersion = env.functionApps.pythonVersion
param privateEndpointSubnetId = ids.subnetIds.privateEndpoint
param logAnalyticsWorkspaceId = ids.logAnalyticsId
param keyVaultName = ids.keyVaultName
param postgresHost = ids.postgresHost
param serviceBusNamespaceFqdn = ids.serviceBusFqdn
param serviceBusResourceGroupName = env.resourceGroup
param functionAppName = ids.functionAppNames.intake
param hostingPlanName = ids.hostingPlanNames.intake
param virtualNetworkSubnetId = ids.subnetIds.intake
param storageAccountName = ids.runtimeStorageName
param storageAccountResourceGroupName = env.resourceGroup
param deploymentPackageContainerName = 'app-package-intake-processor'
param dmerRawContainer = 'raw-dmer'
param dmerPollSchedule = env.functionApps.pollSchedule
param dmerPollEnabled = triggersEnabled
param mercuryAuthTokenUrl = env.mercury.authTokenUrl
param mercuryApiBaseUrl = env.mercury.dmersUrl
param mercuryPageSize = env.mercury.pageSize
param mercuryDailyPollLimit = env.mercury.dailyPollLimit

param costCenter = env.tags.costCenter
param owner = env.tags.owner
param dataClassification = env.tags.dataClassification
param deployedFrom = readEnvironmentVariable('DEPLOYED_FROM', '')
