// runtime-storage.bicep
//
// Purpose: the Function Apps' runtime storage account for one environment --
// what DEV's hand-made `rsbcstorage` (legacy RG rsbc-dmer-ai-optimization-rg)
// does there, now in the environment's own resource group:
//
//   - AzureWebJobsStorage (identity-based, AzureWebJobsStorage__accountName)
//     for all four Function Apps, and the workflow orchestrator's Durable
//     task hub (queues + tables) -- hence blob, queue and table private
//     endpoints;
//   - the Flex Consumption deployment-package containers, one per app (they
//     must exist before the first `func publish`);
//   - `raw-dmer`: the source DMER PDFs Ingest writes and di-processor reads;
//   - `reconciliation-reports`: the reliability app's daily report.
//
// Kept separate from the data account (stdmer<env>cac<inst>) on purpose:
// the Function Apps get Storage Blob Data Owner here, with an ABAC condition
// excluding raw-dmer for every app but intake (function-app.bicep's
// blobDeniedContainerNames), so source PDFs and app internals stay apart.
//
// Same settings as rsbcstorage: StorageV2 Standard_LRS, shared key off,
// public network access Enabled with default Deny (see storage-account.bicep
// for why), TLS 1.2, blob and container soft delete 7 days, VNet rules for
// the environment's subnets.
//
// Role assignments are not made here: each Function App template grants its
// own identity (function-app.bicep), and main.bicep grants di-processor
// Reader on raw-dmer (ingestRaw* parameters).

targetScope = 'resourceGroup'

import { regionAbbreviation, resourceName } from 'modules/shared/naming.bicep'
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

@description('Storage SKU.')
param skuName string = 'Standard_LRS'

@description('Resource ID of the private-endpoint subnet (network.bicep output privateEndpointSubnetId).')
param privateEndpointSubnetId string

@description('Subnets allowed through the storage firewall (VNet rules), as on rsbcstorage: the PE, intake, CAE and orchestrator subnets.')
param virtualNetworkSubnetIds array = []

@description('Resource IDs trusted through the storage firewall (resource instance rules), e.g. the environment\'s Document Intelligence account.')
param trustedResourceIds array = []

@description('Keep Microsoft Defender for Storage\'s sensitive-data scanner in the resource instance rules (environment.json defenderForStorage.dataScannerAccess); see modules/storage/storage-account.bicep. False (default) adds nothing.')
param trustDefenderDataScanner bool = false

@description('Blob and container soft-delete retention in days (rsbcstorage: 7).')
param softDeleteDays int = 7

@description('Function App names whose deployment-package containers to create: one app-package-<app> container each.')
param functionAppNames array = [
  'intake-processor'
  'workflow-orchestrator'
  'driver-orchestrator'
  'reliability'
]

@description('Cost centre tag.')
param costCenter string = 'RSBC'

@description('Owner tag.')
param owner string = 'RSBC-DMER'

@description('Data classification tag.')
param dataClassification string = 'protected-b'

@description('Git commit the deployment is made from (tag deployedFrom).')
param deployedFrom string = ''

var tags = union(
  buildTags(environment, 'runtime-storage', costCenter, owner, dataClassification),
  buildProvenanceTags(deployedFrom)
)

// stdmerrt<env><region><instance>, e.g. stdmerrttestcac001 (18 characters).
var accountName = toLower('stdmerrt${environment}${regionAbbreviation(location)}${instance}')

var packageContainerNames = [for app in functionAppNames: 'app-package-${app}']

module account 'modules/storage/storage-account.bicep' = {
  name: '${deployment().name}-account'
  params: {
    name: accountName
    location: location
    tags: tags
    skuName: skuName
    trustedResourceIds: trustedResourceIds
    trustDefenderDataScanner: trustDefenderDataScanner
    privateEndpointSubnetId: privateEndpointSubnetId
    privateEndpointName: resourceName('pe-st', 'runtime', environment, instance)
    additionalPrivateEndpointGroups: [
      'queue'
      'table'
    ]
    allowSharedKeyAccess: false
    virtualNetworkSubnetIds: virtualNetworkSubnetIds
    blobSoftDeleteDays: softDeleteDays
    containerSoftDeleteDays: softDeleteDays
  }
}

module containers 'modules/storage/blob-containers.bicep' = {
  name: '${deployment().name}-containers'
  params: {
    storageAccountName: account.outputs.name
    containerNames: concat(
      [
        'raw-dmer'
        'reconciliation-reports'
      ],
      packageContainerNames
    )
  }
}

@description('Name of the runtime storage account (the Function App templates\' storageAccountName / runtimeStorageAccountName).')
output name string = account.outputs.name

@description('Resource ID of the runtime storage account.')
output id string = account.outputs.id

@description('Deployment-package container per Function App, in functionAppNames order.')
output packageContainerNames array = packageContainerNames
