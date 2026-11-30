targetScope = 'resourceGroup'

@description('Existing resource-group scoped apply identity for this KnownFaces site.')
param identityName string
param repository string
param repositoryId string
param repositoryOwnerId string
@description('Immutable subject prefix verified against the repository OIDC configuration.')
param subjectPrefix string

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: identityName
}

// Only the called workflow has this claim. Its job also pins the owner, event,
// protected branch, caller workflow and activation operation before login.
resource binding 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2025-01-31-preview' = {
  parent: identity
  name: 'installed-activation'
  properties: {
    issuer: 'https://token.actions.githubusercontent.com'
    audiences: [
      'api://AzureADTokenExchange'
    ]
    claimsMatchingExpression: {
      languageVersion: 1
      value: 'claims[\'sub\'] eq \'${subjectPrefix}:environment:knownfaces-preview\' and claims[\'repository_id\'] eq \'${repositoryId}\' and claims[\'repository_owner_id\'] eq \'${repositoryOwnerId}\' and claims[\'job_workflow_ref\'] eq \'${repository}/.github/workflows/installed-writer.yml@refs/heads/main\''
    }
  }
}
