# Changelog

## [0.10.0](https://github.com/apelabs-dev/hermes-finance/compare/v0.9.1...v0.10.0) (2026-12-31)


### Features

* **accounts:** rename bank connections ([#87](https://github.com/apelabs-dev/hermes-finance/issues/87)) ([76622bc](https://github.com/apelabs-dev/hermes-finance/commit/76622bc3128b597d020147ca9d5c651ed810554f))

## [0.9.1](https://github.com/apelabs-dev/hermes-finance/compare/v0.9.0...v0.9.1) (2026-12-28)


### Bug Fixes

* **budgets:** keep a late bill in Left to spend until it's charged ([#84](https://github.com/apelabs-dev/hermes-finance/issues/84)) ([e1bedca](https://github.com/apelabs-dev/hermes-finance/commit/e1bedca88d454d10989d17dbee73224b0dfbd14d))

## [0.9.0](https://github.com/apelabs-dev/hermes-finance/compare/v0.8.1...v0.9.0) (2026-12-24)


### Features

* **accounts:** hide an account from every total ([#72](https://github.com/apelabs-dev/hermes-finance/issues/72)) ([ce652d7](https://github.com/apelabs-dev/hermes-finance/commit/ce652d7360fbc7aab267914583b267e14743947a))
* **accounts:** leave an account out of chosen sections ([#76](https://github.com/apelabs-dev/hermes-finance/issues/76)) ([44e8cb9](https://github.com/apelabs-dev/hermes-finance/commit/44e8cb94696dd19862113287419e557fb964d23d))
* **accounts:** link a synced loan or mortgage to a car or home ([#71](https://github.com/apelabs-dev/hermes-finance/issues/71)) ([4f4ca8a](https://github.com/apelabs-dev/hermes-finance/commit/4f4ca8a8940fb628d7a255b1778e004366007e40))
* add read-only Enable Banking account sync ([#59](https://github.com/apelabs-dev/hermes-finance/issues/59)) ([f051a90](https://github.com/apelabs-dev/hermes-finance/commit/f051a90bb1930972fb7258ff42296894c6ad844b)), closes [#58](https://github.com/apelabs-dev/hermes-finance/issues/58)
* **doctor:** report Enable Banking setup and list it in the docs ([#63](https://github.com/apelabs-dev/hermes-finance/issues/63)) ([d37a8b1](https://github.com/apelabs-dev/hermes-finance/commit/d37a8b1384deb032023fba65a180c04c06bced1e))
* **doctor:** report SimpleFIN setup ([#65](https://github.com/apelabs-dev/hermes-finance/issues/65)) ([479960e](https://github.com/apelabs-dev/hermes-finance/commit/479960ef1faf5f88ce6cc9a840580b2d6d3a4f10))
* **enablebanking:** connect, renew and disconnect a European bank in the dashboard ([#77](https://github.com/apelabs-dev/hermes-finance/issues/77)) ([0f9062b](https://github.com/apelabs-dev/hermes-finance/commit/0f9062bf4ae6075bb309a478d4322102d8395bdc))
* **reports:** steadier paycheck forecast and planned one-off deposits ([#78](https://github.com/apelabs-dev/hermes-finance/issues/78)) ([364324d](https://github.com/apelabs-dev/hermes-finance/commit/364324d301a163a3dd6937296fa252555a79db4a))
* **simplefin:** group accounts by bank when the provider sends no connections ([#75](https://github.com/apelabs-dev/hermes-finance/issues/75)) ([ebbc83d](https://github.com/apelabs-dev/hermes-finance/commit/ebbc83dc32d5d78478ffe75f96d35c06bdd80f5f))


### Bug Fixes

* **charts:** redraw after a browser GPU restart; repair Nightly tests ([#69](https://github.com/apelabs-dev/hermes-finance/issues/69)) ([8f58038](https://github.com/apelabs-dev/hermes-finance/commit/8f58038f7664d3f5dfe766fa1be59c8ff7200859))
* correct payments to hidden cards, evening dates and light-theme form errors ([#83](https://github.com/apelabs-dev/hermes-finance/issues/83)) ([7c79f2b](https://github.com/apelabs-dev/hermes-finance/commit/7c79f2b1e79a02984c2cbf0b685b0877b341b297))
* **doctor:** match the Enable Banking settings sync actually uses ([#64](https://github.com/apelabs-dev/hermes-finance/issues/64)) ([1734b4c](https://github.com/apelabs-dev/hermes-finance/commit/1734b4c5221bd0ab941fa606981018726fc2a2b0))
* **enablebanking:** connect without a DNS wait and keep the renewal date on one line ([#79](https://github.com/apelabs-dev/hermes-finance/issues/79)) ([2b57c2e](https://github.com/apelabs-dev/hermes-finance/commit/2b57c2e037f543c3604a0b94322efdc6975b216b))
* **link:** connect a login that reports an account with no last-4 digits ([#70](https://github.com/apelabs-dev/hermes-finance/issues/70)) ([4a355ad](https://github.com/apelabs-dev/hermes-finance/commit/4a355ad4fd2150785038a139313fd36fea3e1d4d))
* **sync:** fail and say so when a Plaid bank has no keys to sync with ([#80](https://github.com/apelabs-dev/hermes-finance/issues/80)) ([3899e7e](https://github.com/apelabs-dev/hermes-finance/commit/3899e7e1be7238fb0c24ab50ae7c0db79c24963a))
* **valuation:** keep a hidden home's address out of the scheduled job's log ([#82](https://github.com/apelabs-dev/hermes-finance/issues/82)) ([86ec7ad](https://github.com/apelabs-dev/hermes-finance/commit/86ec7ad1d3fd6ee6785d19a53a5291be7fff463f))

## [0.8.1](https://github.com/apelabs-dev/hermes-finance/compare/v0.8.0...v0.8.1) (2026-12-04)


### Bug Fixes

* update the security model for the token journal, backups, SimpleFIN link and PDF guard ([#55](https://github.com/apelabs-dev/hermes-finance/issues/55)) ([e629a50](https://github.com/apelabs-dev/hermes-finance/commit/e629a50585eb6e4e4212d93630a77f280c02941f))

## [0.8.0](https://github.com/apelabs-dev/hermes-finance/compare/v0.7.0...v0.8.0) (2026-12-03)


### Features

* **access:** proxy mode may bind a network address when its proxy is a named peer ([#38](https://github.com/apelabs-dev/hermes-finance/issues/38)) ([8cf66ed](https://github.com/apelabs-dev/hermes-finance/commit/8cf66edbe286b0d270a2a42d4f54ea71eb334be7))
* connect a second login at the same bank ([#42](https://github.com/apelabs-dev/hermes-finance/issues/42)) ([8c8653b](https://github.com/apelabs-dev/hermes-finance/commit/8c8653b49316cf303e4b9cf64337229fbf646c79))


### Bug Fixes

* **access:** name the peer and the reason when a proxy peer is refused ([#45](https://github.com/apelabs-dev/hermes-finance/issues/45)) ([a654ea0](https://github.com/apelabs-dev/hermes-finance/commit/a654ea05d0b523616cac17ea68fb690dd54bc246))
* **access:** quote the peer value in the refusal, so a blank one is visible ([#48](https://github.com/apelabs-dev/hermes-finance/issues/48)) ([bd68100](https://github.com/apelabs-dev/hermes-finance/commit/bd681000939143b2520a41f18b2483193ac4eec9))
* finance sync skips SimpleFIN items in the Plaid pass and exits non-zero when an item failed ([#35](https://github.com/apelabs-dev/hermes-finance/issues/35)) ([e00c49a](https://github.com/apelabs-dev/hermes-finance/commit/e00c49a23cd084a8f2182508ba251827e0e317ec))
* **pdfimport:** one lifecycle owner for the guard child, and fail closed without RLIMIT_CORE ([#49](https://github.com/apelabs-dev/hermes-finance/issues/49)) ([82bd35e](https://github.com/apelabs-dev/hermes-finance/commit/82bd35e98e04a29227a21c43d8a73452cfd85fe1))
* **pdfimport:** the guard's time limit is CPU time, and a read without a CPU budget is refused ([#43](https://github.com/apelabs-dev/hermes-finance/issues/43)) ([c41efd6](https://github.com/apelabs-dev/hermes-finance/commit/c41efd643154ae9d9657f4b6dc8e4a27b9efcc64))
* **reports:** wrap the forecast range at 390 px, and pin the month-end browser tests to a fixture day ([#53](https://github.com/apelabs-dev/hermes-finance/issues/53)) ([19809c7](https://github.com/apelabs-dev/hermes-finance/commit/19809c7b4244e0b783cca5a21f0358aa2c29fdbf))
* **simplefin:** the Hermes daily job reads the SimpleFIN access link in Hermes credential mode ([#44](https://github.com/apelabs-dev/hermes-finance/issues/44)) ([b29674c](https://github.com/apelabs-dev/hermes-finance/commit/b29674cb572bd538532a38173e722e34e741cfd5))
* the Reports consistency test pins the CLI clock, so it no longer fails after the fixture day ([#36](https://github.com/apelabs-dev/hermes-finance/issues/36)) ([b77b126](https://github.com/apelabs-dev/hermes-finance/commit/b77b126e1cc32e6b66190657995291b8c1fb031c))

## [0.7.0](https://github.com/apelabs-dev/hermes-finance/compare/v0.6.0...v0.7.0) (2026-11-26)


### Features

* the Reports pages in the demo, a Cash flow click-through, a Forecast hover card, the audited Reports numbers, and the Ask button and folding suggestions ([#32](https://github.com/apelabs-dev/hermes-finance/issues/32)) ([ea74eaa](https://github.com/apelabs-dev/hermes-finance/commit/ea74eaa96deedd75c93718c6cd6fa20c0a502f72))

## [0.6.0](https://github.com/apelabs-dev/hermes-finance/compare/v0.5.0...v0.6.0) (2026-11-26)


### Features

* the Transactions time window on the Reports pages, info icons, real checkboxes ([#30](https://github.com/apelabs-dev/hermes-finance/issues/30)) ([ba3d484](https://github.com/apelabs-dev/hermes-finance/commit/ba3d48458d0e7ceee9763d377e1e1020f0599217))

## [0.5.0](https://github.com/apelabs-dev/hermes-finance/compare/v0.4.0...v0.5.0) (2026-11-25)


### Features

* PDF statement import, Reports, Cash flow and Forecast ([#28](https://github.com/apelabs-dev/hermes-finance/issues/28)) ([347b81e](https://github.com/apelabs-dev/hermes-finance/commit/347b81eff8976001441157e03a0687b3e6329e90))

## [0.4.0](https://github.com/apelabs-dev/hermes-finance/compare/v0.3.0...v0.4.0) (2026-11-23)


### Features

* 0.4.0 - SimpleFIN, multi-currency accounts, user-managed categories and CLI brains ([#25](https://github.com/apelabs-dev/hermes-finance/issues/25)) ([41283d0](https://github.com/apelabs-dev/hermes-finance/commit/41283d0feb2e6c6079b7f4ecfca5cc6c5ecb3d29))

## [0.3.0](https://github.com/apelabs-dev/hermes-finance/compare/v0.2.6...v0.3.0) (2026-11-15)


### Features

* **accounts:** one durable account policy for every read ([#12](https://github.com/apelabs-dev/hermes-finance/issues/12)) ([#17](https://github.com/apelabs-dev/hermes-finance/issues/17)) ([f844e88](https://github.com/apelabs-dev/hermes-finance/commit/f844e8846554df5e9c6a4eb8f7b383f9274a9b63))
* demo live AI answers any question, on by default, with a quota lock ([#13](https://github.com/apelabs-dev/hermes-finance/issues/13)) ([40c1c5d](https://github.com/apelabs-dev/hermes-finance/commit/40c1c5da515b9111e3225cc0c77e03e9b5d06040))


### Bug Fixes

* demo dates stay inside their month label and in order ([#15](https://github.com/apelabs-dev/hermes-finance/issues/15)) ([42667b9](https://github.com/apelabs-dev/hermes-finance/commit/42667b9ce81aa648393208f3333b6dd62d44cfed))
* **sync:** only call /transactions/sync for Items that grant Transactions ([#16](https://github.com/apelabs-dev/hermes-finance/issues/16)) ([8cace31](https://github.com/apelabs-dev/hermes-finance/commit/8cace31f60b1a0355ee961fe8c81406c00cd5d45))
* unred the nightly gate and the weekly demo ([#22](https://github.com/apelabs-dev/hermes-finance/issues/22)) ([0aec41c](https://github.com/apelabs-dev/hermes-finance/commit/0aec41c70cf703098e67ff604dd10ccb23d236cf))
* unstick the nightly gate and stop a stale sync error overwriting a newer one ([#18](https://github.com/apelabs-dev/hermes-finance/issues/18)) ([6ac7302](https://github.com/apelabs-dev/hermes-finance/commit/6ac7302c967c5b3d90474fecafa9c797c22d78f0))

## [0.2.6](https://github.com/apelabs-dev/hermes-finance/compare/v0.2.5...v0.2.6) (2026-11-02)


### Miscellaneous Chores

* release 0.2.6 ([#9](https://github.com/apelabs-dev/hermes-finance/issues/9)) ([6c484b4](https://github.com/apelabs-dev/hermes-finance/commit/6c484b4cb8ad5e296c19145ddbd888367fb7ab3d))

## [0.2.5](https://github.com/apelabs-dev/hermes-finance/compare/v0.2.4...v0.2.5) (2026-10-27)


### Bug Fixes

* demo server listens without a reverse DNS lookup first ([5673364](https://github.com/apelabs-dev/hermes-finance/commit/5673364b6686c76be47fd257cb8f1b5ed2bf485e))
* slow-machine sweep: a locked-out Ask turn times out instead of a 500; deadlock detector sees pool threads; demo server dies with its parent ([7e0732b](https://github.com/apelabs-dev/hermes-finance/commit/7e0732b517bd82d8211164202953e14e70bf0081))
* slow-machine tests wait for state; demo server dies with its parent via a stdin pipe; count-up bound allows page lag ([0cb5a0e](https://github.com/apelabs-dev/hermes-finance/commit/0cb5a0e7005c2243bcf822bfd4d0d897bdb331c0))

## [0.2.4](https://github.com/apelabs-dev/hermes-finance/compare/v0.2.3...v0.2.4) (2026-10-26)


### Bug Fixes

* **check:** a nested layout gate cannot deadlock the browser workers ([2c4ea5e](https://github.com/apelabs-dev/hermes-finance/commit/2c4ea5ee2c25fae55d69445f2c0db85e825e73fd))
* **demo:** car and landmark pages show a real photo and their estimates ([3194312](https://github.com/apelabs-dev/hermes-finance/commit/3194312e70562ece006679082c86e002d597ab8c))
* **demo:** photo file names match the parity check ([6dedaf7](https://github.com/apelabs-dev/hermes-finance/commit/6dedaf733c1d3007d14e957d82bb0eb56bb58168))
* **demo:** real stock holdings show their logo ([5245008](https://github.com/apelabs-dev/hermes-finance/commit/5245008380f716f55a41dd342afa0d41d3b010e7))
* **test:** the trickle deadline test gives its first step time ([efa0a19](https://github.com/apelabs-dev/hermes-finance/commit/efa0a199ca164275aea343b4e98ea67d44e0f53f))
* **test:** two timing assumptions a slow CI runner broke ([debe8c1](https://github.com/apelabs-dev/hermes-finance/commit/debe8c1464814bcd7394dcea159e78c6c26c8c1a))
* **test:** unknown-state wait test fits a slow runner ([436c5d4](https://github.com/apelabs-dev/hermes-finance/commit/436c5d417630239c415c734b39b40e423465ad60))
* Transactions month label on phones matches Overview and Budgets ([181930e](https://github.com/apelabs-dev/hermes-finance/commit/181930eaa99da504a0a9383c2de0358eeee9b890))
* user-filed transaction rows, Nightly suite on the macOS runner ([8dbca13](https://github.com/apelabs-dev/hermes-finance/commit/8dbca13fa97ca540226720d24b7a6ea38e36b33d))

## [0.2.3](https://github.com/apelabs-dev/hermes-finance/compare/v0.2.2...v0.2.3) (2026-10-26)


### Bug Fixes

* Transactions month pill matches the other pages; demo v2 build, live-AI worker and weekly rebuild ([e31162d](https://github.com/apelabs-dev/hermes-finance/commit/e31162d9945d72fa31608a1e3bcc3b3d9be4fc8f))

## [0.2.2](https://github.com/apelabs-dev/hermes-finance/compare/v0.2.1...v0.2.2) (2026-10-26)


### Bug Fixes

* macOS Ask/lookup crash fixes, plugin credentials through Hermes, setup and card-payment fixes, motion and alert layout ([2ffc430](https://github.com/apelabs-dev/hermes-finance/commit/2ffc43095765debb1e389eae1299903fd1da0e3b))
* **release:** mask the repository's own URL in the release scan ([2c3c130](https://github.com/apelabs-dev/hermes-finance/commit/2c3c130d9958b9221bc587d7150c3458ec62508e))

## [0.2.1](https://github.com/apelabs-dev/hermes-finance/compare/v0.2.0...v0.2.1) (2026-10-25)


### Bug Fixes

* first-run fixes from the clean-machine acceptance run ([df2aafb](https://github.com/apelabs-dev/hermes-finance/commit/df2aafb55c059a8f0b2c71a3a02f1fb1d3b0e47e))
* let categories under a group budget get a budget of their own ([5c1e5b7](https://github.com/apelabs-dev/hermes-finance/commit/5c1e5b744a18b2f6538cec69de7fea0d634a01d3))

## 0.2.0

Beta release. The standalone Hermes plugin requires a trusted app checkout prepared
with Python 3.12 and `uv sync`; set `HERMES_FINANCE_APP_DIR` to its root. Installation
and local reads need no bank or API key. `uv run finance doctor` explains optional
integration setup. The plugin adapter remains compatible with Python 3.11.

Release versions now agree across the app, plugin manifest and lockfile. Catalog
preparation remains gated on a public export, an immutable pin and policy review.
