from collections import defaultdict
import re

from ..model import Candidate
from .contracts import normalized


def chunks(value):
    return tuple(dict.fromkeys(re.findall(r'[^\W_]+', normalized(value))))


def path_values(values):
    expanded = set()
    for raw in values:
        path = raw.split('/')
        expanded.update('/'.join(path[:length]) for length in range(1,len(path)+1))
    return expanded


def build(rows, policy, previous, changed):
    lookup = defaultdict(lambda: defaultdict(list))
    for key, row in sorted(rows.items()):
        for field, value in row['facets'].items():
            for path in sorted(path_values([normalized(value)])):
                lookup[field][path].append(key)
    table = {key: {'title': normalized(row['title']), 'tags': [normalized(tag) for tag in row['tags']]}
             for key, row in rows.items()}
    return {'lookup': lookup, 'table': table, 'aliases': policy.aliases, 'query_max': policy.term_cap}


def facet_mask(lookup, constraints):
    included = None
    for key, desired in constraints.items():
        if key not in lookup:
            return set()
        options = [normalized(part) for part in desired.split(',') if part.strip()]
        choices = set().union(*(lookup[key].get(part, ()) for part in options))
        included = choices if included is None else choices.intersection(included)
        if not included:
            break
    return included


def frontier(index, request):
    constraints = {}
    # Operator fields travel with the request. The index only applies declared dimensions.
    for label, requested in request.facets.items():
        if label in index['lookup']:
            constraints[label] = requested
    return facet_mask(index['lookup'], constraints), constraints


def label_strength(value):
    split = [segment for segment in value.split('/') if segment]
    return 1/(max(1,len(split)))


def explain(index, key, constraints):
    preferences = {}
    for dimension, query in constraints.items():
        table = index['lookup'][dimension]
        values = []
        for search in query.split(','):
            option = normalized(search)
            if key not in table.get(option, []):
                continue
            values.append(option)
        preferences[dimension] = sorted(set(values),key=lambda value:(label_strength(value),value))
    return preferences


def query(index, rows, request):
    full = normalized(request.query)
    keyword = index['aliases'].get(full, full)
    terms = chunks(keyword)[:index['query_max']]
    restrict, selected_facets = frontier(index,request)
    if not terms and not selected_facets:
        return []
    pool = sorted(rows if restrict is None else restrict.intersection(rows))
    selected = []
    for key in pool:
        row = index['table'][key]
        title_hits = [term for term in terms if term in row['title']]
        tag_hits = [term for term in terms if any(term in tag for tag in row['tags'])]
        coverage = len(set(title_hits + tag_hits)) / len(terms) if terms else 1.0
        if coverage < .5:
            continue
        emph = len(title_hits) / len(terms) if terms else 1.0
        proof = {'type': 'facet_match', 'matched_terms': sorted(set(title_hits + tag_hits)),
                 'fields': explain(index,key,selected_facets)}
        selected.append(Candidate(key, rows[key], coverage*.7 + emph*.3, (proof,), source='facets'))
    return selected
