// Preliminary direct parser/provider/loader probe. Input is a saved provider seed.
import './node-guard.cjs';
import { readFileSync } from 'node:fs';
import { parseShotComposition } from '@/tools/video-editor/data/shotComposition.ts';
import { parseTimelineBundle } from '@/tools/video-editor/data/typed/timelineBundle.ts';
import { InMemoryDataProvider } from '@/tools/video-editor/testing/InMemoryDataProvider.ts';
import { loadTimelineJsonFromProvider } from '@/tools/video-editor/lib/timeline-data.ts';
function checkActions(loaded: any) {
  for (const row of loaded.rows) for (const action of row.actions) {
    for (const key of ['start', 'end']) {
      if (typeof action[key] !== 'number' || !Number.isFinite(action[key]))
        throw new Error(`action ${action.id}.${key}: expected number`);
    }
  }
}
async function main() {
  const envelopes = JSON.parse(readFileSync(0, 'utf8') || '[]');
  for (const {name, config, registry, bundle: envelope} of envelopes) {
    if (envelope == null) {
      console.error(`saved envelope ${name}: absent`);
      continue;
    }
    try {
      const parsed = parseTimelineBundle(envelope);
      const provider = new InMemoryDataProvider({fixture: {config, registry, bundle: parsed}});
      checkActions(await loadTimelineJsonFromProvider(provider, 'fixture'));
      console.error(`saved envelope ${name}: parsed and loaded`);
    } catch (error) {
      throw new Error(`saved envelope ${name}: ${error}`);
    }
  }
  if (!process.argv[2]) return;
  const seed = JSON.parse(readFileSync(process.argv[2], 'utf8'));
  const bundle = seed.bundle === null ? null : parseTimelineBundle(seed.bundle);
  if (seed.composition !== undefined) parseShotComposition(seed.composition);
  const provider = new InMemoryDataProvider({fixture: {...seed, bundle}});
  const loaded = await loadTimelineJsonFromProvider(provider, 'fixture');
  checkActions(loaded);
  process.stdout.write(JSON.stringify(loaded) + '\n');
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
