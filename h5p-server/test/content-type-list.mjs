// The adjusted content type list, without a server: node test/content-type-list.mjs
import { adjustContentTypeList, featuredTypes } from '../src/content-type-list.js';

let failed = 0;
const check = (name, ok) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${name}`); if (!ok) failed++; };
// as the editor sorts it: lowest popularity first, types without one last
const order = (list) => [...list].sort((a, b) => (a.popularity ?? Infinity) - (b.popularity ?? Infinity)).map((l) => l.machineName);

const hub = [
    { machineName: 'H5P.InteractiveVideo', installed: true, popularity: 1, summary: 'Create videos', description: 'Create videos enriched with interactions' },
    { machineName: 'H5P.MultiChoice', installed: true, popularity: 3, summary: 'Create questions', description: 'Create flexible multiple choice questions' },
    { machineName: 'H5P.Chart', installed: false, popularity: 2, summary: 'Charts', description: 'Quickly generate charts' },
];
const own = [
    { machineName: 'H5P.DeepZoomPage', installed: true, description: '' },
    { machineName: 'H5P.DeepZoomQuestion', installed: true, description: '' },
];
const descriptions = { 'H5P.DeepZoomPage': 'A zoomable image with layers', 'H5P.DeepZoomQuestion': '' };
const describe = async (l) => descriptions[l.machineName];

const plain = await adjustContentTypeList([...hub, ...own]);
check('without settings the list is unchanged', JSON.stringify(plain) === JSON.stringify([...hub, ...own]));

const list = await adjustContentTypeList([...hub, ...own], {
    installedOnly: true, featured: featuredTypes(' H5P.DeepZoomPage, H5P.DeepZoomQuestion ,'), describe,
});
check('installedOnly drops types that are not installed', !list.some((l) => l.machineName === 'H5P.Chart'));
check('featured types come first, in the given order',
    JSON.stringify(order(list)) === JSON.stringify(['H5P.DeepZoomPage', 'H5P.DeepZoomQuestion', 'H5P.InteractiveVideo', 'H5P.MultiChoice']));
const page = list.find((l) => l.machineName === 'H5P.DeepZoomPage');
check('an own type gets its library.json description as summary and description',
    page.summary === 'A zoomable image with layers' && page.description === page.summary);
check('a type without a description stays without one', !list.find((l) => l.machineName === 'H5P.DeepZoomQuestion').summary);
check('Hub descriptions are kept', list.find((l) => l.machineName === 'H5P.MultiChoice').summary === 'Create questions');
const failing = await adjustContentTypeList(own, { describe: async () => { throw new Error('gone'); } });
check('a library that cannot be read keeps its entry', failing.length === 2);

console.log(failed ? `\n${failed} failed` : '\nall passed');
process.exit(failed ? 1 : 0);
