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

## Publishing

A repository that builds `dev.gabion` libraries publishes from the release
workflow of its `main` branch, with the action in [`publish/`](publish/):
the build lays its versions out in a directory as for any Maven repository,
and the action uploads them.

```yaml
permissions:
  id-token: write
steps:
  - uses: gabion-dev/maven-repository/publish@v1
    with:
      directory: build/repository
      role: maven-repository-publisher-<repository>
```

The action signs in with the repository's publishing role and runs
[`publish/publish.py`](publish/publish.py), which:

- first asks the bucket to take a write without its condition and a
  deletion, and publishes nothing unless both are refused;
- writes every file once; a file already there with the same bytes is
  passed over, so a release that stopped half-way is run again, and one
  with other bytes stops the release: a changed library is a new version;
- gives every file but a signature its MD5, SHA-1, SHA-256 and SHA-512
  checksums, and checks those the layout carries;
- writes each version list last, merged with the copy in the bucket and only
  over it.

`python3 publish/publish.py --dry-run <directory>` says what would be
published. The checks of the script run against a bucket in memory under the
same policy: `python3 -m unittest discover --start-directory publish`.

A new publishing repository is a new role in `template.yaml`, limited to the
paths of its libraries, trusting the subject GitHub's token gives that
repository: `repo:<owner>@<owner id>/<repository>@<repository id>:ref:refs/heads/main`
(the API `repos/<owner>/<repository>/actions/oidc/customization/sub` gives the
prefix).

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
  The token names the repository by its owner's and its own ID as well as by
  name, and so does the role's trust: a repository that takes over a deleted
  or renamed name is not trusted.

## The infrastructure

Two CloudFormation templates, both in `us-east-1`, where CloudFront takes
its certificate from.

[`template.yaml`](template.yaml) is the repository itself:

- a private S3 bucket with versioning, readable only through CloudFront;
- a CloudFront distribution at the repository's host name, with its own
  certificate validated in DNS; released files are cached, the version lists
  are not, so a new version is visible to the next build;
- the `A` and `AAAA` records of the host name in Route 53;
- GitHub's OIDC provider and one publishing role per repository that
  releases libraries here.

Its stack follows the `main` branch of this repository: CloudFormation Git
sync applies every commit that changes the template or
[`deployment.yaml`](deployment.yaml), which names the template and its
parameters.

[`bootstrap.yaml`](bootstrap.yaml) is what that needs, created once from the
console:

- the role Git sync works under, which may hand the stack only the service
  role below;
- the service role the stack is created and changed with: the repository's
  bucket, the records of one hosted zone, GitHub's OIDC provider and the
  publishing roles, and besides them CloudFront distributions and ACM
  certificates; no other service;
- the permissions boundary every publishing role is created with: whatever
  a commit writes into a publishing role, it cannot do more than read and
  write the repository's files.
