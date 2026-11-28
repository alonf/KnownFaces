targetScope = 'resourceGroup'

@description('Dedicated globally unique site name. Use the built-in TLS hostname for the pilot.')
@minLength(3)
@maxLength(50)
param siteName string
param location string = resourceGroup().location
@allowed(['blocked', 'production', 'synthetic'])
param edgeState string = 'blocked'
@minLength(64)
@maxLength(64)
param gatewaySha string
@minLength(64)
@maxLength(64)
param packageSha string

var suffix = uniqueString(resourceGroup().id, siteName)
var active = edgeState != 'blocked'
@description('Use the previously reviewed loader only when restoring a captured baseline.')
param loaderBase64 string = loadFileAsBase64('../gateway/start-private-package.cjs')
resource plan 'Microsoft.Web/serverfarms@2024-11-01' existing = {name: '${siteName}-plan'}
resource packages 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {name: 'kf${suffix}'}
resource site 'Microsoft.Web/sites@2024-11-01' = {
  name: siteName
  location: location
  kind: 'app,linux'
  identity: { type: 'SystemAssigned' }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    publicNetworkAccess: active ? 'Enabled' : 'Disabled'
    clientAffinityEnabled: false
  }
}
resource web 'Microsoft.Web/sites/config@2024-11-01' = {
  parent: site
  name: 'web'
  properties: {
    linuxFxVersion: 'NODE|22-lts'
    appCommandLine: 'printenv KF_PACKAGE_LOADER | base64 -d | node'
    alwaysOn: true
    ftpsState: 'Disabled'
    minTlsVersion: '1.2'
    scmMinTlsVersion: '1.2'
    httpLoggingEnabled: false
    detailedErrorLoggingEnabled: false
    requestTracingEnabled: false
    ipSecurityRestrictions: []
    ipSecurityRestrictionsDefaultAction: active ? 'Allow' : 'Deny'
    scmIpSecurityRestrictionsUseMain: false
    scmIpSecurityRestrictionsDefaultAction: 'Deny'
    appSettings: [
      { name: 'KF_PACKAGE_LOADER', value: loaderBase64 }
      { name: 'KF_EDGE_STATE', value: edgeState }
      { name: 'KF_GATEWAY_SHA', value: gatewaySha }
      { name: 'KF_PACKAGE_URL', value: 'https://${packages.name}.blob.${environment().suffixes.storage}/gateway/${packageSha}.zip' }
      { name: 'KF_PACKAGE_SHA', value: packageSha }
      { name: 'WEBSITES_ENABLE_APP_SERVICE_STORAGE', value: 'true' }
    ]
  }
}
