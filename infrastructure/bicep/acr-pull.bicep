// acr-pull.bicep
//
// Purpose: let an environment's di-processor identity pull images from the
// shared container registry crrsbcdmersharedtools001 (tools subscription,
// rg-rsbc-dmer-tools). Deployed scoped to the registry's resource group:
//
//   az deployment group create --subscription <tools> -g rg-rsbc-dmer-tools \
//     -f acr-pull.bicep -p registryName=crrsbcdmersharedtools001 principalId=<id>
//
// Grants AcrPull only. The registry itself is not redeployed (that would
// rewrite its settings and its pull/push lists, which belong to every
// environment); the role assignment name is the one
// modules/containerregistry/container-registry.bicep uses, so the two never
// create duplicates.
//
// Network: TEST/PROD pull through the registry's private endpoint in the
// tools spoke, through the vWAN hub. The platform must allow that path
// (TEST/PROD to tools on 443); provision.sh checks it from the jump box.

targetScope = 'resourceGroup'

@description('Name of the existing registry, e.g. crrsbcdmersharedtools001.')
param registryName string

@description('Principal ID of the identity to grant AcrPull (the environment\'s id-rsbc-dmer-di-processor-<env>-<inst>).')
param principalId string

var acrPullRoleId = '7f951dda-4ed3-4680-a7ca-43fe172d538d'

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}

resource acrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, principalId, acrPullRoleId)
  scope: registry
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPullRoleId)
  }
}

@description('Resource ID of the AcrPull assignment.')
output roleAssignmentId string = acrPull.id
