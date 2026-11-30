# App import spike

App c8ad1d7af2d84d6c8b914317260f45638690fec1, clean at start. `node -v`: v22.23.5; `.nvmrc` requests v20.19.4. Used available Node. `npm ci --legacy-peer-deps` exited 0; full output in npm-ci.log.

`spike.ts` failed with `ERR_PACKAGE_PATH_NOT_EXPORTED` for `@remotion/media` because the external .ts entry was treated as CommonJS (spike.log). Using an ESM `.mts` entry succeeds; aliases resolve via the App's tsconfig paths:

```sh
cd /home/user/codex/q5/astrid-app
TSX_TSCONFIG_PATH="$PWD/tsconfig.json" ./node_modules/.bin/tsx /home/user/codex/q5/out/spike.mts
```

Exit 0; spike-esm.log records direct calls to the real parser and loader with the real InMemoryDataProvider. The empty envelope is solely an import proof, not a coverage witness. No App-side change required.
