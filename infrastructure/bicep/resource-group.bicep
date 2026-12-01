// resource-group.bicep
//
// Purpose: the environment's application resource group,
// rg-rsbc-dmer-<env>, with the standard and provenance tags. Subscription
// scope (az deployment sub create). subscription.bicep does the same as its
// first step for DEV; provision.sh deploys this on its own so each step can
// be verified and resumed separately.

targetScope = 'subscription'

import { buildProvenanceTags, buildTags } from 'modules/shared/tags.bicep'

@description('Environment short name.')
@allowed([
  'dev'
  'test'
  'prod'
])
param environment string

@description('Azure region (policy allows Canada Central and Canada East).')
@allowed([
  'canadacentral'
  'canadaeast'
])
param location string = 'canadacentral'

@description('Resource group name, e.g. rg-rsbc-dmer-test.')
param name string = 'rg-rsbc-dmer-${environment}'

@description('Cost centre tag.')
param costCenter string = 'RSBC'

@description('Owner tag.')
param owner string = 'RSBC-DMER'

@description('Data classification tag.')
param dataClassification string = 'protected-b'

@description('Git commit the deployment is made from (tag deployedFrom).')
param deployedFrom string = ''

module group 'modules/shared/resource-group.bicep' = {
  name: '${deployment().name}-rg'
  params: {
    name: name
    location: location
    tags: union(
      buildTags(environment, 'shared', costCenter, owner, dataClassification),
      buildProvenanceTags(deployedFrom)
    )
  }
}

@description('Name of the resource group.')
output name string = name
