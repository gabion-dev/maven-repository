# maven-repository

The Maven repository [Gabion](https://github.com/gabion-dev) applications take
`dev.gabion` libraries from, served at **https://maven.gabion.dev/**, and the
one CloudFormation template that declares it: [`template.yaml`](template.yaml).

## Using it

A build reads the repository like any other Maven repository: no account and
no token. Name it for the `dev.gabion` group only, so that no other
repository can hand the build a library under that group and this one is
never asked for anything else:

```kotlin
repositories {
    mavenCentral()
    exclusiveContent {
        forRepository {
            maven { url = uri("https://maven.gabion.dev/") }
        }
        filter { includeGroup("dev.gabion") }
    }
}
```

The layout is the standard Maven one, for example
`https://maven.gabion.dev/dev/gabion/<artifact>/<version>/<artifact>-<version>.jar`,
with `maven-metadata.xml` listing the versions of each library.

## What the repository guarantees

These hold by the bucket's own policy, whoever publishes:

- **A published file never changes.** Every upload has to be conditional on
  the file not existing yet; S3 refuses one that would replace a file.
- **Nothing is deleted.** Deleting a file or an earlier version of it is
  refused to everyone. The only files that change are the version lists
  (`maven-metadata.xml` and its checksums), and only by a write conditional
  on the copy the publisher read, so two releases cannot lose each other's
  version.
- **Only our release workflows publish,** each only its own libraries, and
  only when it runs from the `main` branch of its repository. They sign in
  with GitHub's short-lived OIDC token; no access key is stored anywhere.

## The infrastructure

`template.yaml` creates, in one stack:

- a private S3 bucket with versioning, readable only through CloudFront;
- a CloudFront distribution at the repository's host name; released files
  are cached, the version lists are not, so a new version is visible to the
  next build;
- the `A` and `AAAA` records of the host name in Route 53;
- GitHub's OIDC provider and one publishing role per repository that
  releases libraries here.

The stack is created in `us-east-1`, the region CloudFront takes
certificates from. Its parameters are the host name, the Route 53 zone, the
ACM certificate covering the host name, the bucket name and the GitHub
organization; all but the certificate have defaults.
