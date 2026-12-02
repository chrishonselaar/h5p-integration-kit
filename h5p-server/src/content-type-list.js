// The editor's list of content types ("Select content type"), adjusted for a host with its own content types.
//
// h5p-server lists content types from the H5P Hub with a description, an icon and a popularity rank; the
// list shows the lowest rank first. A content type installed here but not on the Hub (your own) arrives
// with no description and no rank, so it sits unexplained at the bottom of a list of 50 or more. Its icon
// comes from an icon.svg in the library folder, if there is one.
//
// adjustContentTypeList() takes the list h5p-server made and:
//  - keeps only installed types when the user may not install (no Hub "Get" buttons);
//  - gives a type without a description the `description` from its library.json (describe() returns it);
//  - puts the `featured` machine names first, in the given order (popularity below every Hub rank).

export async function adjustContentTypeList(libraries, { installedOnly = false, featured = [], describe = async () => '' } = {}) {
    const listed = installedOnly ? libraries.filter((library) => library.installed) : libraries;
    return Promise.all(listed.map(async (library) => {
        const adjusted = { ...library };
        if (library.installed && !library.description && !library.summary) {
            const description = await describe(library).catch(() => '');
            if (description) Object.assign(adjusted, { description, summary: description });
        }
        const rank = featured.indexOf(library.machineName);
        if (rank >= 0) adjusted.popularity = rank - featured.length;
        return adjusted;
    }));
}

export function featuredTypes(value) {
    return (value || '').split(',').map((name) => name.trim()).filter(Boolean);
}
