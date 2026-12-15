// main.bicepparam -- shared core; deployed twice
//
// Step parameters for main.bicep. Every value comes from ../environment.json
// (the environment's single source of truth) or from environment variables
// provision.sh sets: LZ_NAMESPACE (landing-zone namespace, kept out of the
// repo), DEPLOYED_FROM (git commit),
// PG_ENTRA_ADMIN_OBJECT_ID / PG_ENTRA_ADMIN_NAME / PG_ENTRA_ADMIN_TYPE (the
// Postgres Entra admin: the engineer running provision.sh), and
// DEPLOY_DI_PROCESSOR: 'false' for the first deployment (shared core only),
// 'true' once the Container Apps environment, the OpenAI key secret,
// runtime storage and AcrPull exist (adds the di-processor Container App
// and its Reader role on the runtime account's raw-dmer).
// Identical in deployment/test/params and deployment/prod/params.

using '../../../infrastructure/bicep/main.bicep'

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

var deployDiProcessor = readEnvironmentVariable('DEPLOY_DI_PROCESSOR', 'false') == 'true'

param environment = env.environment
param location = env.location
param instance = env.instance
param privateEndpointSubnetId = ids.subnetIds.privateEndpoint

// Document Intelligence and data storage
param documentIntelligenceSku = env.documentIntelligence.sku
param disableLocalAuthDocumentIntelligence = env.documentIntelligence.disableLocalAuth
param storageSkuName = env.storage.sku
param storageBlobSoftDeleteDays = env.storage.blobSoftDeleteDays
param storageTrustDefenderDataScanner = env.defenderForStorage.dataScannerAccess
param blobContainerNames = env.storage.containers
param allowSharedKeyAccess = false
param storageVirtualNetworkSubnetIds = [
  ids.subnetIds.privateEndpoint
  ids.subnetIds.intake
  ids.subnetIds.containerApps
  ids.subnetIds.orchestrator
]

// Service Bus
param serviceBusSkuName = env.serviceBus.sku

// Postgres: Entra-only in TEST/PROD; the admin is the engineer running provision.sh
param postgresPasswordAuthEnabled = env.postgres.passwordAuthEnabled
param postgresEntraAdmin = {
  objectId: readEnvironmentVariable('PG_ENTRA_ADMIN_OBJECT_ID')
  principalName: readEnvironmentVariable('PG_ENTRA_ADMIN_NAME')
  principalType: readEnvironmentVariable('PG_ENTRA_ADMIN_TYPE', 'User')
}
param postgresSkuName = env.postgres.skuName
param postgresSkuTier = env.postgres.skuTier
param postgresStorageSizeGB = env.postgres.storageSizeGB
param postgresAutoGrow = env.postgres.autoGrow
param postgresBackupRetentionDays = env.postgres.backupRetentionDays
param postgresGeoRedundantBackup = env.postgres.geoRedundantBackup
param postgresHighAvailabilityMode = env.postgres.highAvailabilityMode
param postgresAvailabilityZone = env.postgres.availabilityZone

// di-processor Container App (second deployment only)
param containerAppsEnvironmentId = deployDiProcessor ? ids.containerAppsEnvironmentId : ''
param diProcessorImage = env.containerApps.diProcessorImage
param diProcessorMinReplicas = env.containerApps.diProcessorMinReplicas
param diProcessorMaxReplicas = env.containerApps.diProcessorMaxReplicas
param diProcessorOcrConcurrency = env.containerApps.diProcessorOcrConcurrency
// Extra di-processor apps, each OCRing against its own Document Intelligence
// account (main.bicep diProcessorShards); absent = 1.
param diProcessorShards = env.containerApps.?diProcessorShards ?? 1
param containerRegistryServer = env.containerApps.registry.server
param logAnalyticsWorkspaceId = ids.logAnalyticsId
param diCustomModelId = env.documentIntelligence.customModelId
param openAiEndpoint = env.openAi.endpoint
param openAiDeployment = env.openAi.deployment
param openAiApiVersion = env.openAi.apiVersion
param openAiApiKeySecretUri = ids.openAiApiKeySecretUri
param ingestRawStorageAccountName = deployDiProcessor ? ids.runtimeStorageName : ''
param ingestRawStorageResourceGroup = env.resourceGroup
param ingestRawContainerName = 'raw-dmer'

param costCenter = env.tags.costCenter
param owner = env.tags.owner
param dataClassification = env.tags.dataClassification
param deployedFrom = readEnvironmentVariable('DEPLOYED_FROM', '')
