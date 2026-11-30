// Offline row-3 projection from a saved provider seed, using the actual App loader.
import './node-guard.cjs';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { parseTimelineBundle } from '@/tools/video-editor/data/typed/timelineBundle.ts';
import { InMemoryDataProvider } from '@/tools/video-editor/testing/InMemoryDataProvider.ts';
import { loadTimelineJsonFromProvider } from '@/tools/video-editor/lib/timeline-data.ts';

function sorted(value: any): any {
  if (Array.isArray(value)) return value.map(sorted);
  if (value && typeof value === 'object') return Object.fromEntries(Object.keys(value).sort().map(k => [k, sorted(value[k])]));
  return value;
}
function pick(value: any, keys: string[]) {
  return Object.fromEntries(keys.filter(key => value[key] !== undefined).map(key => [key, value[key]]));
}
async function main() {
  const [file, snapshot, agentSha, appSha, editedClip, editedAt] = process.argv.slice(2);
  if (!file || !['before-update', 'after-rollback', 'after-re-update'].includes(snapshot) ||
      !/^[0-9a-f]{40}$/.test(agentSha ?? '') || !/^[0-9a-f]{40}$/.test(appSha ?? '') ||
      !editedClip || editedAt === undefined || !Number.isFinite(Number(editedAt))) {
    throw new Error('usage: project-snapshot.mts SEED SNAPSHOT AGENT_SHA APP_SHA EDITED_CLIP EDITED_START_SECONDS');
  }
  const seed = JSON.parse(readFileSync(file, 'utf8'));
  if (!seed.config || !seed.registry || !seed.bundle) throw new Error('seed must contain saved config, registry and bundle');
  const bundle = parseTimelineBundle(seed.bundle);
  const provider = new InMemoryDataProvider({fixture: {...seed, bundle}});
  const loaded = await loadTimelineJsonFromProvider(provider, 'fixture');
  const config: any = loaded.config;
  const registry: any = loaded.registry;
  const clips = config.clips.map((clip: any) => {
    const asset = registry.assets?.[clip.asset];
    return {...pick(clip, ['id', 'clipType', 'track', 'asset', 'at', 'from', 'to', 'hold', 'speed', 'volume', 'muted', 'opacity']),
      ...(asset ? {media: pick(asset, ['media_id', 'object_id', 'type', 'duration'])} : {})};
  });
  const kinds = new Set(clips.map((clip: any) => String(clip.media?.type ?? clip.clipType).split('/')[0]));
  for (const kind of ['image', 'video', 'audio']) if (!kinds.has(kind)) throw new Error(`missing ${kind} clip in loader projection`);
  const edit = clips.find((clip: any) => clip.id === editedClip);
  if (!edit || edit.at !== Number(editedAt)) throw new Error(`expected edited clip ${editedClip} at ${editedAt}`);
  const projection = {output: pick(loaded.output, ['fps', 'resolution', 'width', 'height']),
    tracks: loaded.tracks.map(track => pick(track, ['id', 'kind', 'label'])),
    clipOrder: loaded.clipOrder, clips,
    rows: loaded.rows.map(row => ({id: row.id, actions: row.actions.map(a => pick(a, ['id', 'start', 'end']))}))};
  // Fields unknown to the served release are not inferred; these are volatile provider fields.
  const result = {format_version: 1, agent_sha: agentSha, app_sha: appSha, snapshot,
    source_bundle_sha256: createHash('sha256').update(JSON.stringify(sorted(seed.bundle))).digest('hex'),
    projection, excluded_fields: [
      {path: '$.configVersion', reason: 'provider revision counter; not a timeline edit', source: 'src/tools/video-editor/lib/timeline-data.ts:101'},
      {path: '$.head', reason: 'revision identity changes across the journey', source: 'src/tools/video-editor/lib/timeline-data.ts:104'},
      {path: '$.resolvedConfig.registry.*.src', reason: 'resolved provider URLs are environment-dependent', source: 'src/tools/video-editor/lib/timeline-data.ts:108'},
      {path: '$.signature', reason: 'derived resolved-state signature includes nonsemantic provider data', source: 'src/tools/video-editor/lib/timeline-data.ts:116'},
    ]};
  process.stdout.write(JSON.stringify(sorted(result)) + '\n');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
