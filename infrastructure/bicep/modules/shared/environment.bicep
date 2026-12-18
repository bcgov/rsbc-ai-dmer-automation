// environment.bicep
//
// Purpose: names and resource IDs of one environment, derived from its
// deployment/<env>/environment.json, for the deployment/<env>/params/*.bicepparam
// files (compile-time import):
//
//   import { environmentIds } from '../../../infrastructure/bicep/modules/shared/environment.bicep'
//   var env = loadJsonContent('../environment.json')
//   var ids = environmentIds(env, readEnvironmentVariable('LZ_NAMESPACE'))
//
// Every name follows the existing convention (naming.bicep), so the IDs here
// match what the templates create. Pure functions only -- no resources.

import { regionAbbreviation, resourceName, storageAccountName } from 'naming.bicep'

@description('The landing-zone networking names, with {namespace} replaced.')
@export()
func networkNames(env object, namespace string) object => {
  vnetResourceGroup: replace(env.network.vnetResourceGroup, '{namespace}', namespace)
  vnetName: replace(env.network.vnetName, '{namespace}', namespace)
}

@description('Resource ID of a subnet in the environment\'s spoke VNet.')
@export()
func subnetId(env object, namespace string, subnetName string) string =>
  '/subscriptions/${env.subscriptionId}/resourceGroups/${networkNames(env, namespace).vnetResourceGroup}/providers/Microsoft.Network/virtualNetworks/${networkNames(env, namespace).vnetName}/subnets/${subnetName}'

@description('Resource ID of a resource in the environment\'s application resource group.')
@export()
func appResourceId(env object, resourceType string, name string) string =>
  '/subscriptions/${env.subscriptionId}/resourceGroups/${env.resourceGroup}/providers/${resourceType}/${name}'

@description('Every name and ID the parameter files need.')
@export()
func environmentIds(env object, namespace string) object => {
  vnetResourceGroup: networkNames(env, namespace).vnetResourceGroup
  vnetName: networkNames(env, namespace).vnetName
  subnetIds: {
    bastion: subnetId(env, namespace, 'AzureBastionSubnet')
    privateEndpoint: subnetId(env, namespace, 'snet-rsbc-dmer-pe-${env.environment}-${env.instance}')
    intake: subnetId(env, namespace, 'snet-rsbc-dmer-intake-processor-${env.environment}')
    containerApps: subnetId(env, namespace, 'snet-rsbc-dmer-cae-${env.environment}')
    orchestrator: subnetId(env, namespace, 'snet-rsbc-dmer-orchestrator-${env.environment}')
  }
  // Data account, runtime account, Key Vault.
  dataStorageName: storageAccountName(env.environment, env.location, env.instance)
  runtimeStorageName: toLower('stdmerrt${env.environment}${regionAbbreviation(env.location)}${env.instance}')
  keyVaultName: 'kv-rsbc-dmer-${env.environment}-${env.instance}'
  // Shared core (main.bicep).
  serviceBusName: resourceName('sb', 'shared', env.environment, env.instance)
  serviceBusFqdn: '${resourceName('sb', 'shared', env.environment, env.instance)}.servicebus.windows.net'
  serviceBusId: appResourceId(env, 'Microsoft.ServiceBus/namespaces', resourceName('sb', 'shared', env.environment, env.instance))
  postgresName: resourceName('psql', 'shared', env.environment, env.instance)
  postgresHost: '${resourceName('psql', 'shared', env.environment, env.instance)}.postgres.database.azure.com'
  postgresId: appResourceId(env, 'Microsoft.DBforPostgreSQL/flexibleServers', resourceName('psql', 'shared', env.environment, env.instance))
  documentIntelligenceName: resourceName('di', 'shared', env.environment, env.instance)
  documentIntelligenceId: appResourceId(env, 'Microsoft.CognitiveServices/accounts', resourceName('di', 'shared', env.environment, env.instance))
  // The extra di-processor shards' OCR accounts (main.bicep diProcessorShards).
  documentIntelligenceShardIds: map(
    range(2, (env.containerApps.?diProcessorShards ?? 1) - 1),
    shard => appResourceId(env, 'Microsoft.CognitiveServices/accounts', resourceName('di', 'ocr${shard}', env.environment, env.instance))
  )
  diProcessorIdentityName: resourceName('id', 'di-processor', env.environment, env.instance)
  // Monitoring and Container Apps.
  logAnalyticsName: resourceName('log', 'shared', env.environment, env.instance)
  logAnalyticsId: appResourceId(env, 'Microsoft.OperationalInsights/workspaces', resourceName('log', 'shared', env.environment, env.instance))
  containerAppsEnvironmentName: resourceName('cae', 'shared', env.environment, env.instance)
  containerAppsEnvironmentId: appResourceId(env, 'Microsoft.App/managedEnvironments', resourceName('cae', 'shared', env.environment, env.instance))
  openAiApiKeySecretUri: 'https://kv-rsbc-dmer-${env.environment}-${env.instance}.vault.azure.net/secrets/azure-openai-api-key'  // pragma: allowlist secret
  // Function Apps (names as in DEV: func-rsbc-dmer-<app>-<env>, plans asp-rsbc-dmer-<app>-<env>-<inst>).
  functionAppNames: {
    intake: 'func-rsbc-dmer-intake-processor-${env.environment}'
    workflow: 'func-rsbc-dmer-workflow-orchestrator-${env.environment}'
    driver: 'func-rsbc-dmer-driver-orchestrator-${env.environment}'
    reliability: 'func-rsbc-dmer-reliability-${env.environment}'
  }
  // Each Function App's Application Insights component has the app's name.
  appInsightsIds: [
    appResourceId(env, 'Microsoft.Insights/components', 'func-rsbc-dmer-intake-processor-${env.environment}')
    appResourceId(env, 'Microsoft.Insights/components', 'func-rsbc-dmer-workflow-orchestrator-${env.environment}')
    appResourceId(env, 'Microsoft.Insights/components', 'func-rsbc-dmer-driver-orchestrator-${env.environment}')
    appResourceId(env, 'Microsoft.Insights/components', 'func-rsbc-dmer-reliability-${env.environment}')
  ]
  hostingPlanNames: {
    intake: 'asp-rsbc-dmer-intake-processor-${env.environment}-${env.instance}'
    workflow: 'asp-rsbc-dmer-workflow-orchestrator-${env.environment}-${env.instance}'
    driver: 'asp-rsbc-dmer-driver-orchestrator-${env.environment}-${env.instance}'
    reliability: 'asp-rsbc-dmer-reliability-${env.environment}-${env.instance}'
  }
}
