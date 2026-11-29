targetScope = 'resourceGroup'

param siteName string
@description('Exact prefix returned by the repository OIDC customization API.')
param repositorySubject string

var account = 'kf${uniqueString(resourceGroup().id, siteName)}'
resource site 'Microsoft.Web/sites@2024-11-01' existing = { name: siteName }
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = { name: account }
resource service 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource packages 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: service
  name: 'routine'
  properties: { publicAccess: 'None' }
}
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${siteName}-routine'
  location: resourceGroup().location
}
resource trust 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = {
  parent: identity
  name: 'routine-main'
  properties: {
    issuer: 'https://token.actions.githubusercontent.com'
    audiences: ['api://AzureADTokenExchange']
    subject: '${repositorySubject}:environment:knownfaces-routine'
  }
}
var writer = extensionResourceId(resourceGroup().id, 'Microsoft.Authorization/roleDefinitions', guid(resourceGroup().id, 'knownfaces-role', 'publish-blob'))
resource publisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: packages
  name: guid(packages.id, identity.id, writer)
  properties: { principalId: identity.properties.principalId, principalType: 'ServicePrincipal', roleDefinitionId: writer }
}
var reader = subscriptionResourceId('Microsoft.Authorization/roleDefinitions','2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')
resource runtime 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: packages
  name: guid(packages.id, site.id, reader)
  properties: { principalId: site.identity.principalId, principalType: 'ServicePrincipal', roleDefinitionId: reader }
}
output storageId string = storage.id
output routineClientId string = identity.properties.clientId
