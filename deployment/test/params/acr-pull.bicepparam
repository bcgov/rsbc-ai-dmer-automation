// acr-pull.bicepparam -- deployed to the tools registry's resource group
//
// Step parameters for acr-pull.bicep. Every value comes from ../environment.json
// (the environment's single source of truth) or from environment variables
// provision.sh sets: LZ_NAMESPACE (landing-zone namespace, kept out of the
// repo), DEPLOYED_FROM (git commit),
// DI_PROCESSOR_PRINCIPAL_ID (the environment's di-processor identity,
// looked up by provision.sh).
// Identical in deployment/test/params and deployment/prod/params.

using '../../../infrastructure/bicep/acr-pull.bicep'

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

param registryName = env.containerApps.registry.name
param principalId = readEnvironmentVariable('DI_PROCESSOR_PRINCIPAL_ID')
