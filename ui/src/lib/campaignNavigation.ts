// The detail view uses its own page and sort parameters for campaign runs.
export function campaignPath(id: number, listQuery?: string | null, edit = false) {
    const path = `/campaigns/${id}${edit ? '/edit' : ''}`;
    return listQuery ? `${path}?${new URLSearchParams({ list: listQuery })}` : path;
}

export function campaignListPath(listQuery: string | null) {
    const source = new URLSearchParams(listQuery ?? '');
    const query = new URLSearchParams();
    for (const key of ['page', 'sort_by', 'sort_order']) {
        const value = source.get(key);
        if (value) query.set(key, value);
    }
    const serialized = query.toString();
    return serialized ? `/campaigns?${serialized}` : '/campaigns';
}
