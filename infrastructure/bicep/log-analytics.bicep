// log-analytics.bicep
//
// Purpose: the environment's Log Analytics workspace, log-rsbc-dmer-shared-<env>-<inst>.
// Every Application Insights component (the four Function Apps) and the
// Container Apps environment send their logs here, and the log alerts in
// monitoring.bicep query it.
//
// DEV has no such workspace of its own: it uses the platform's
// DefaultWorkspace-<subscription>-CCAN, which TEST and PROD don't have (no
// DefaultResourceGroup-CCAN exists there). Same settings as that workspace:
// PerGB2018, 30-day retention, no daily cap.
//
// The platform's own diagnostic settings (setByPolicy-*, cbs-logging-*)
// keep sending audit logs to its central workspace; this one is ours.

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

@description('Retention in days (DEV\'s workspace: 30).')
param retentionInDays int = 30

@description('Cost centre tag.')
param costCenter string = 'RSBC'

@description('Owner tag.')
param owner string = 'RSBC-DMER'

@description('Data classification tag.')
param dataClassification string = 'protected-b'

@description('Git commit the deployment is made from (tag deployedFrom).')
param deployedFrom string = ''

module workspace 'modules/monitor/log-analytics-workspace.bicep' = {
  name: '${deployment().name}-workspace'
  params: {
    name: resourceName('log', 'shared', environment, instance)
    location: location
    tags: union(
      buildTags(environment, 'monitoring', costCenter, owner, dataClassification),
      buildProvenanceTags(deployedFrom)
    )
    retentionInDays: retentionInDays
    skuName: 'PerGB2018'
  }
}

@description('Resource ID of the workspace (the Function App templates\' and container-apps-env.bicep\'s logAnalyticsWorkspaceId).')
output id string = workspace.outputs.id

@description('Name of the workspace.')
output name string = workspace.outputs.name
