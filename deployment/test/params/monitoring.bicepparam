// monitoring.bicepparam
//
// Step parameters for monitoring.bicep. Every value comes from ../environment.json
// (the environment's single source of truth) or from environment variables
// provision.sh sets: LZ_NAMESPACE (landing-zone namespace, kept out of the
// repo), DEPLOYED_FROM (git commit), and ALERT_EMAIL_ADDRESSES (comma-separated
// alert recipients, kept out of the public repo; empty = no email recipients).
// Identical in deployment/test/params and deployment/prod/params.

using '../../../infrastructure/bicep/monitoring.bicep'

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
var alertEmails = readEnvironmentVariable('ALERT_EMAIL_ADDRESSES', '')

param environment = env.environment
param location = env.location
param alertsEnabled = env.monitoring.alertsEnabled
param alertEmailAddresses = empty(alertEmails) ? [] : map(split(alertEmails, ','), address => trim(address))
param logAnalyticsWorkspaceId = ids.logAnalyticsId
param serviceBusNamespaceId = ids.serviceBusId
param postgresServerId = ids.postgresId
param documentIntelligenceId = ids.documentIntelligenceId
param documentIntelligenceShardIds = ids.documentIntelligenceShardIds
param portalOnlyAlerts = env.monitoring.portalOnlyAlerts
param failureAnomaliesAppInsightsIds = ids.appInsightsIds

param costCenter = env.tags.costCenter
param owner = env.tags.owner
param dataClassification = env.tags.dataClassification
param deployedFrom = readEnvironmentVariable('DEPLOYED_FROM', '')
