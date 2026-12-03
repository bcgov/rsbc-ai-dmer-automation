// key-vault.bicep
//
// Purpose: the environment's Key Vault, kv-rsbc-dmer-<env>-<inst>, through
// modules/keyvault/keyvault.bicep (RBAC, private endpoint, purge
// protection). DEV deployed that module on its own with
// deployment/dev/keyvault.parameters.json, which hardcodes the DEV
// di-processor identity's principal ID; here it is looked up by name, so a
// recreated identity doesn't leave a stale grant.
//
// Grants Key Vault Secrets User on the vault to the di-processor identity
// (its Container App reads azure-openai-api-key through a Key Vault
// reference). Each Function App template grants its own identity Secrets
// User on just the secrets it reads.
//
// Secrets are never created here: provision.sh sets them from the jump box
// (the vault has no public access), with an expiry within 90 days and a
// content type, as policy Enforce-GR-KeyVault requires.
//
// The vault name is reserved for 90 days if the vault is deleted (purge
// protection), so provision.sh checks it before the first deployment.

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

@description('Resource ID of the private-endpoint subnet (network.bicep output privateEndpointSubnetId).')
param privateEndpointSubnetId string

@description('Cost centre tag.')
param costCenter string = 'RSBC'

@description('Owner tag.')
param owner string = 'RSBC-DMER'

@description('Data classification tag.')
param dataClassification string = 'protected-b'

@description('Git commit the deployment is made from (tag deployedFrom).')
param deployedFrom string = ''

// Created by main.bicep (shared core), which runs before this step.
resource diProcessorIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: resourceName('id', 'di-processor', environment, instance)
}

module vault 'modules/keyvault/keyvault.bicep' = {
  name: '${deployment().name}-vault'
  params: {
    name: 'kv-rsbc-dmer-${environment}-${instance}'
    location: location
    tags: union(
      buildTags(environment, 'shared', costCenter, owner, dataClassification),
      buildProvenanceTags(deployedFrom)
    )
    privateEndpointSubnetId: privateEndpointSubnetId
    privateEndpointName: 'pe-kv-rsbc-dmer-${environment}-${instance}'
    softDeleteRetentionInDays: 90
    secretReaderPrincipalIds: [
      diProcessorIdentity.properties.principalId
    ]
  }
}

@description('Name of the vault (the Function App templates\' keyVaultName).')
output name string = 'kv-rsbc-dmer-${environment}-${instance}'

@description('Resource ID of the vault.')
output id string = vault.outputs.id

@description('Vault URI, e.g. https://kv-rsbc-dmer-test-001.vault.azure.net/.')
output uri string = vault.outputs.uri
