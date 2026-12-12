# Publishing a release

The default release is built on an Apple silicon Mac. Pushing a tag alone does not
upload files. The optional [GitHub workflow](../.github/workflows/release.yml) runs
only when `SIDETAB_CI_RELEASE` is `true` and requires the same signing key.

1. Update the changelog, desktop and Windows crate versions and lockfiles, Windows
   version resource and installer fallback, Mac bundle version and Android version.
   Increase `CFBundleVersion` and `versionCode` for each release.
2. Start from a clean `main` with passing checks. Follow the [build setup](../CONTRIBUTING.md).
   Confirm the original signing key is in `~/.config/sidetab/` before building.
   A new key cannot update installed copies.
3. Build Android first so the Mac bundle includes the matching APK:

```sh
./scripts/build-android.sh
SIDETAB_SIGN_IDENTITY=- ./scripts/build-mac.sh --no-install
codesign --verify --deep --strict dist/Sidetab.app
cmp dist/sidetab.apk dist/Sidetab.app/Contents/Resources/sidetab.apk
```

The APK signer SHA-256 digest must match
`d7f7a82d52d425d9e6be536097eb39cc15d7bbedc0055724f02c0937a0fed2c5`.
Check the version, try pairing, and review the install instructions and third-party
notices before publishing.

```sh
cd dist
ditto -c -k --keepParent --norsrc Sidetab.app Sidetab-macos-arm64.zip
cp sidetab.apk Sidetab-android.apk
shasum -a 256 Sidetab-macos-arm64.zip Sidetab-android.apk NOTICES.txt > SHA256SUMS
```

Tag the tested commit as `vX.Y.Z`. Attach the ZIP, APK, notices and checksums to
the GitHub release. Keep the filenames stable: onboarding and the README link to
them directly. After publishing, download both files from the README and check
them against `SHA256SUMS`.