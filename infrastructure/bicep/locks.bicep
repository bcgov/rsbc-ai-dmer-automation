// locks.bicep
//
// Purpose: CanNotDelete locks on an environment's stateful resources, so
// they can't be deleted by mistake (by a person, a script or a resource
// group delete): the Postgres server, the Key Vault, the data and runtime
// storage accounts and the Service Bus namespace. Updates still work.
//
// Applied in PROD only (deployment/prod/environment.json locks.enabled);
// TEST stays unlocked so teardown-test.sh can remove it. To delete a locked
// resource, a person with Owner removes its lock first, deliberately.

targetScope = 'resourceGroup'

import { regionAbbreviation, resourceName, storageAccountName } from 'modules/shared/naming.bicep'

@description('Environment short name.')
@allowed([
  'dev'
  'test'
  'prod'
])
param environment string

@description('Azure region (for the storage account names).')
param location string = resourceGroup().location

@description('Instance suffix.')
param instance string = '001'

@description('Lock notes shown in the Portal.')
param notes string = 'Protects ${environment} data. Remove deliberately, with approval, before deleting.'

resource postgres 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' existing = {
  name: resourceName('psql', 'shared', environment, instance)
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: 'kv-rsbc-dmer-${environment}-${instance}'
}

resource dataStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName(environment, location, instance)
}

resource runtimeStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: toLower('stdmerrt${environment}${regionAbbreviation(location)}${instance}')
}

resource serviceBus 'Microsoft.ServiceBus/namespaces@2024-01-01' existing = {
  name: resourceName('sb', 'shared', environment, instance)
}

resource postgresLock 'Microsoft.Authorization/locks@2020-05-01' = {
  name: 'lock-cannotdelete'
  scope: postgres
  properties: {
    level: 'CanNotDelete'
    notes: notes
  }
}

resource vaultLock 'Microsoft.Authorization/locks@2020-05-01' = {
  name: 'lock-cannotdelete'
  scope: vault
  properties: {
    level: 'CanNotDelete'
    notes: notes
  }
}

resource dataStorageLock 'Microsoft.Authorization/locks@2020-05-01' = {
  name: 'lock-cannotdelete'
  scope: dataStorage
  properties: {
    level: 'CanNotDelete'
    notes: notes
  }
}

resource runtimeStorageLock 'Microsoft.Authorization/locks@2020-05-01' = {
  name: 'lock-cannotdelete'
  scope: runtimeStorage
  properties: {
    level: 'CanNotDelete'
    notes: notes
  }
}

resource serviceBusLock 'Microsoft.Authorization/locks@2020-05-01' = {
  name: 'lock-cannotdelete'
  scope: serviceBus
  properties: {
    level: 'CanNotDelete'
    notes: notes
  }
}
