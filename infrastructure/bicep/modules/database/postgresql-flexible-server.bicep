// postgresql-flexible-server.bicep
//
// Purpose: PostgreSQL Flexible Server backing the revised architecture's
// schema (database/migrations/V0001__create_dmer_pipeline_schema.sql,
// docs/development/data-model.md) -- originally written to capture
// rsbc-ai-database-dev's live configuration (provisioned by hand before
// this module existed, back when it backed the original architecture's
// dmer_processing/mercury_links tables, since retired -- see V0002).
//
// Network model: private endpoint (publicNetworkAccess: Disabled), not the
// alternative VNet-delegated-subnet model Postgres Flexible Server also
// supports — matches every other PaaS resource in this repo, which all use
// the private-endpoint pattern (see modules/networking/private-endpoint.bicep).
// The private endpoint itself is deployed separately by whatever composes
// this module (see main.bicep's pattern for Document Intelligence/Storage),
// not created here.
//
// AAD authentication capability is enabled (authConfig.activeDirectoryAuth).
// A Microsoft Entra administrator is created only when `entraAdmin` is given
// (Microsoft.DBforPostgreSQL/flexibleServers/administrators) -- TEST/PROD pass
// the engineer who bootstraps the environment (later a group); DEV's admins
// were added by hand and it passes none, so a DEV redeploy leaves them alone.
// Password authentication is on by default (DEV); TEST/PROD turn it off
// (`passwordAuthEnabled: false`, Entra-only -- the apps never use a password).
// An Entra administrator is a
// genuine prerequisite, not optional: confirmed by testing against a fresh
// server that the password-authenticated admin login alone cannot bootstrap
// per-service AAD roles (e.g. intake-processor's managed identity,
// POSTGRES_USER = <function-app-name>) — pgaadauth_create_principal applies
// a Postgres SECURITY LABEL that only a connection already mapped to a
// Microsoft Entra principal is allowed to apply. Add yourself as the
// server's Microsoft Entra Administrator first (Server -> Settings ->
// Authentication, or `az postgres flexible-server microsoft-entra-admin
// create`), then see services/intake-processor/create-principal.sql +
// roles.sql (run via apply_roles.sh) for the out-of-band SQL bootstrap
// itself — see docs/services/intake-processor.md.

@description('Server name, e.g. rsbc-ai-database-dev.')
param name string

@description('Azure region.')
param location string = resourceGroup().location

@description('Standard resource tags.')
param tags object = {}

@description('Password authentication on (DEV) or off (Entra-only, TEST/PROD). Off: no administrator login is set.')
param passwordAuthEnabled bool = true

@description('Administrator login username. Required when passwordAuthEnabled.')
param administratorLogin string = ''

@secure()
@description('Administrator login password. Required when passwordAuthEnabled. Supply via a pipeline secret, never a parameters.json file.')
param administratorLoginPassword string = ''

@description('Microsoft Entra administrator to create: { objectId, principalName, principalType (User | Group | ServicePrincipal) }. Empty: none is created (DEV, where the admins were added by hand).')
param entraAdmin object = {}

@description('PostgreSQL major version.')
param postgresVersion string = '18'

@description('Compute SKU name, e.g. Standard_B2s.')
param skuName string = 'Standard_B2s'

@description('Compute SKU tier.')
param skuTier string = 'Burstable'

@description('Storage size in GB.')
param storageSizeGB int = 32

@description('Backup retention in days.')
param backupRetentionDays int = 7

@description('Availability zone.')
param availabilityZone string = '2'

@description('Storage autogrow: Enabled or Disabled.')
@allowed([
  'Enabled'
  'Disabled'
])
param autoGrow string = 'Disabled'

@description('Geo-redundant backup: Enabled or Disabled (can only be set when the server is created).')
@allowed([
  'Enabled'
  'Disabled'
])
param geoRedundantBackup string = 'Disabled'

@description('High availability: Disabled, SameZone or ZoneRedundant (General Purpose or Memory Optimized tiers only).')
@allowed([
  'Disabled'
  'SameZone'
  'ZoneRedundant'
])
param highAvailabilityMode string = 'Disabled'

@description('Standby zone for ZoneRedundant high availability; empty lets Azure choose.')
param standbyAvailabilityZone string = ''

resource server 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: name
  location: location
  tags: tags
  sku: {
    name: skuName
    tier: skuTier
  }
  properties: {
    version: postgresVersion
    administratorLogin: passwordAuthEnabled ? administratorLogin : null
    administratorLoginPassword: passwordAuthEnabled ? administratorLoginPassword : null // pragma: allowlist secret
    authConfig: {
      activeDirectoryAuth: 'Enabled'
      passwordAuth: passwordAuthEnabled ? 'Enabled' : 'Disabled' // pragma: allowlist secret
      tenantId: subscription().tenantId
    }
    storage: {
      storageSizeGB: storageSizeGB
      autoGrow: autoGrow
    }
    backup: {
      backupRetentionDays: backupRetentionDays
      geoRedundantBackup: geoRedundantBackup
    }
    highAvailability: highAvailabilityMode == 'Disabled'
      ? {
          mode: 'Disabled'
        }
      : {
          mode: highAvailabilityMode
          standbyAvailabilityZone: empty(standbyAvailabilityZone) ? null : standbyAvailabilityZone
        }
    network: {
      publicNetworkAccess: 'Disabled'
    }
    availabilityZone: availabilityZone
  }
}

// The engineer (later a group) who runs migrations and creates the per-app
// database principals (create-principal.sql) -- pgaadauth_create_principal
// only works from a connection mapped to an Entra principal.
resource entraAdministrator 'Microsoft.DBforPostgreSQL/flexibleServers/administrators@2024-08-01' = if (!empty(entraAdmin)) {
  parent: server
  name: entraAdmin.?objectId ?? 'none'
  properties: {
    principalName: entraAdmin.?principalName ?? ''
    principalType: entraAdmin.?principalType ?? 'User'
    tenantId: subscription().tenantId
  }
}

@description('Resource ID of the server.')
output id string = server.id

@description('Name of the server.')
output name string = server.name

@description('Fully-qualified domain name, e.g. rsbc-ai-database-dev.postgres.database.azure.com — pass to intake-processor.bicep\'s postgresHost parameter.')
output fullyQualifiedDomainName string = server.properties.fullyQualifiedDomainName
