#!/usr/bin/env python3
"""Build a public weekly waiver snapshot from reviewed, dated publisher captures."""
import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import import_waivers as waiver

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
SOURCES = {
    'fantasypros': ('FantasyPros', 'fantasypros_rank', 'fantasypros_bid', 'Public PPR preview; bids use the publisher’s $100 reference.'),
    'rotoballer': ('RotoBaller', 'rotoballer_rank', 'rotoballer_bid', 'Overall priority normalized by position; bid tiers retain source units.'),
    'footballguys': ('Footballguys', None, 'footballguys', 'Percent of annual FAAB.'),
    'nfl': ('NFL', 'nfl', None, 'Published overall waiver priorities, normalized by position.'),
    'blitz': ('Blitz Sports Media', 'blitz', None, 'Published overall waiver priorities, normalized by position.'),
    'cbs': ('CBS Sports', 'cbs', 'cbs', 'Explicit positional add order; remaining FAAB and format-specific tiers. Ambiguous operator-plus-range phrases are omitted.'),
    'dknetwork': ('DK Network', 'dknetwork', 'dknetwork', '12-team PPR, 1QB, four-point passing TDs; percent of remaining FAAB.'),
    'playerprofiler': ('PlayerProfiler', None, 'playerprofiler', 'Published dollar ranges for a $100 reference budget; PPR, six-point passing TDs. Bench-depth tiers remain separate; article order is not a ranking.'),
    'sharp': ('Sharp Football Analysis', 'sharp', None, 'Explicit numbered positional waiver priorities only; Watch List and Deep Cuts are not ranked.'),
    'fantasyalarm': ('FantasyAlarm', None, 'fantasyalarm', 'Source-native FAAB percent ranges; budget basis unspecified. Qualitative waiver priority is not a numeric rank.'),
    'fantasylife': ('FantasyLife', None, 'fantasylife', 'Public preview only. Native percent bids retain league-size, scoring and QB-format tiers; explicitly Superflex-only players keep that qualification and qualitative one-QB No Bid is unavailable, never zero. Budget basis unspecified. Premium sections are unavailable.'),
}

PUBLISHER_HOSTS = {
    'fantasypros': {'www.fantasypros.com'},
    'rotoballer': {'www.rotoballer.com'},
    'footballguys': {'www.footballguys.com'},
    'nfl': {'www.nfl.com', 'amp.nfl.com'},
    'blitz': {'blitzsportsmedia.com'},
    'cbs': {'www.cbssports.com', 'hubapi.cbssports.com'},
    'dknetwork': {'dknetwork.draftkings.com'},
    'playerprofiler': {'www.playerprofiler.com'},
    'sharp': {'www.sharpfootballanalysis.com'},
    'fantasyalarm': {'www.fantasyalarm.com'},
    'fantasylife': {'www.fantasylife.com'},
}
CAPTURE_HOSTS = {key: PUBLISHER_HOSTS[sid] for sid, (_, rank, faab, _) in SOURCES.items()
                 for key in (rank, faab) if key}


def verify_url(key, url):
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.hostname not in CAPTURE_HOSTS[key]
            or parsed.username or parsed.password or parsed.port not in (None, 443)):
        raise ValueError(f'URL does not belong to the public publisher: {key}')


def capture_keys(evidence):
    keys = set(evidence)
    required = set(CAPTURE_HOSTS) - {'dknetwork', 'playerprofiler', 'sharp', 'fantasyalarm', 'fantasylife'}
    if not required <= keys or not keys <= set(CAPTURE_HOSTS) or not keys & {'dknetwork', 'playerprofiler'}:
        raise ValueError('Captures require the core publishers and a current DK Network or PlayerProfiler FAAB edition')
    return [key for key in CAPTURE_HOSTS if key in keys]


def capture_sources(directory, urls):
    capture_keys(urls)
    for key, url in urls.items():
        verify_url(key, url)
    directory.mkdir(parents=True, exist_ok=False)
    evidence = {}
    for key, url in urls.items():
        class PublisherRedirect(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                verify_url(key, newurl)
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        request = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with build_opener(PublisherRedirect()).open(request, timeout=25) as response:
            final_url = response.geturl()
            verify_url(key, final_url)
            raw = response.read(4_000_001)
        if not raw or len(raw) > 4_000_000:
            raise ValueError(f'Unexpected capture size: {key}')
        (directory / (key + '.html')).write_bytes(raw)
        evidence[key] = {
            'url': final_url, 'sha256': hashlib.sha256(raw).hexdigest(),
            'capturedAt': datetime.now(timezone.utc).isoformat(),
        }
    (directory / 'evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')


def read_captures(directory, week):
    with (DATA / 'raw/2026/schedules.csv').open() as schedule:
        game_dates = [date.fromisoformat(row['gameday']) for row in csv.DictReader(schedule)
                      if row['season'] == '2026' and row['week'] == str(week) and row['game_type'] == 'REG']
        kickoff, final_game = min(game_dates), max(game_dates)
    evidence = json.loads((directory / 'evidence.json').read_text())
    pages = {}
    used = {}
    for key in capture_keys(evidence):
        capture = evidence[key]
        raw = (directory / (key + '.html')).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        verify_url(key, capture['url'])
        if digest != capture['sha256']:
            raise ValueError(f'Unverified public capture: {key}')
        html = raw.decode()
        page = waiver.Page(html)
        dates = waiver.publication_dates(html)
        if key == 'fantasypros_rank':
            line = next(line for line in page.lines if line.startswith('Overall Waiver Wire Rankings - '))
            dateline = datetime.strptime(line.rsplit(' - ', 1)[1], '%b %d, %Y').date()
            dates['datePublished'] = dateline.isoformat()
        else:
            titles = ' '.join(node.text() for node in page.root.all('h1'))
            if not re.search(rf'Week\s*{week}\b', titles, re.I):
                raise ValueError(f'Wrong waiver week: {key}')
        published = date.fromisoformat(dates['datePublished'][:10])
        captured_at = datetime.fromisoformat(capture['capturedAt'].replace('Z', '+00:00'))
        # Publishers can revise the current week's advice after Thursday kickoff.
        # Only explicitly week-titled articles can use that extended window.
        # The rolling FantasyPros table has a dateline, so retain its kickoff
        # cutoff to prevent next week's early rankings being labeled this week.
        publication_end = kickoff if key == 'fantasypros_rank' else final_game
        if captured_at.tzinfo is None or not kickoff - timedelta(days=5) <= published <= publication_end or published > captured_at.date():
            raise ValueError(f'Wrong publication window: {key}')
        used[key] = {'url': capture['url'], 'sha256': digest, **dates, 'capturedAt': capture['capturedAt']}
        pages[key] = page
    return pages, used


def blitz_ranks(page):
    # Current editions publish an ordered article rather than the older table.
    # Read explicit numbered headings before considering unrelated table widgets.
    headings = [node.text() for node in page.root.all('h2')
                if re.match(r'^\d+\. ', node.text())]
    if headings:
        rows = []
        for heading in headings:
            match = re.fullmatch(r'(\d+)\. (.+), (QB|RB|WR|TE|K) \(([A-Z]{2,3})\)', heading)
            defense = re.fullmatch(r'(\d+)\. (.+) (?:DEF|DST|D/ST)', heading)
            if match:
                rank, name, pos, source_team = match.groups()
                team = waiver.team_key(source_team)
            elif defense:
                rank, name = defense.groups()
                team, pos = waiver.team_key(name), 'DST'
                name += ' D/ST'
            else:
                raise ValueError('Invalid Blitz numbered player identity')
            if not team or int(rank) != len(rows) + 1:
                raise ValueError('Invalid Blitz article priority sequence/team')
            rows.append({'name': name, 'team': team, 'position': pos, 'overallRank': int(rank)})
        if len(rows) < 10:
            raise ValueError('Blitz article priorities truncated')
        return waiver.overall_to_position(rows)
    # Unnumbered article headings are recommendations, not numeric ranks.
    # Do not substitute a potentially unrelated ranking widget for the article.
    if any(re.fullmatch(r'.+, (QB|RB|WR|TE|K) \([A-Z]{2,3}\)', n.text())
           for n in page.root.all('h2')):
        return []
    table = next((t for t in page.tables() if t and t[0][:3] == ['RK', 'Player', 'Pos']), None)
    if table is None:
        raise ValueError('Blitz numeric priorities unavailable')
    rows = []
    for rank, player, pos, *_ in table[1:]:
        match = re.fullmatch(r'(.+) ([A-Z]+) • (QB|RB|WR|TE|K|DST|DEF)', player)
        if not match or pos != match[3] or not waiver.team_key(match[2]):
            raise ValueError('Invalid Blitz player identity')
        rows.append({'name': match[1], 'team': waiver.team_key(match[2]), 'position': 'DST' if pos == 'DEF' else pos, 'overallRank': int(rank)})
    return waiver.overall_to_position(rows)


def sharp_ranks(page, week):
    positions = {'Quarterback': 'QB', 'Running Back': 'RB', 'Wide Receiver': 'WR', 'Tight End': 'TE'}
    pos = None
    rows, counts = [], {}
    for line in page.lines:
        section = re.fullmatch(rf'Week {week} (Quarterback|Running Back|Wide Receiver|Tight End) Fantasy Football Waiver Wire Pickups', line)
        if section:
            pos = positions[section[1]]
            if pos in counts:
                raise ValueError('Duplicate Sharp positional section')
            counts[pos] = 0
            continue
        if line in {'Watch List', 'Deep Cuts'} or line.startswith('Week '):
            pos = None
        if not pos or not re.match(r'^\d+\. ', line):
            continue
        match = re.fullmatch(r'(\d+)\. (.+), (.+) [—–] Available in \d+(?:\.\d+)?% of ESPN leagues', line)
        team = waiver.team_key(match[3]) if match else None
        if match and match[3] == 'Bucs':
            team = 'TB'
        if not match or not team or int(match[1]) != counts[pos] + 1:
            raise ValueError('Invalid Sharp numbered positional identity/order')
        counts[pos] += 1
        rows.append({'name': match[2], 'team': team, 'position': pos,
                     'rank': int(match[1]), 'method': waiver.METHOD_POSITION})
    if set(counts) != set(positions.values()) or not all(counts.values()) or len(rows) < 10:
        raise ValueError('Sharp positional waiver list truncated')
    return rows


def dk_facts(page, week):
    start = page.lines.index(f'Week {week} FAAB Rankings')
    rows = []
    bids = []
    for heading, bid_line in zip(page.lines[start + 1:], page.lines[start + 2:]):
        priced = re.match(r'Bid: (\d+(?:\.\d+)?)% of remaining FAAB\b', bid_line)
        if not priced:
            continue
        match = re.fullmatch(r'(\d+)\. (.+), (QB|RB|WR|TE|K), (.+)', heading)
        defense = re.fullmatch(r'(\d+)\. (.+) D/ST', heading)
        if match:
            rank, name, pos, team = match.groups()
        elif defense:
            rank, team = defense.groups()
            name, pos = team + ' D/ST', 'DST'
        else:
            raise ValueError('Unrecognized DK Network ranked bid')
        team = waiver.team_key(team)
        if not team or int(rank) != len(rows) + 1:
            raise ValueError('DK Network priority sequence changed')
        player = {'name': name, 'position': pos, 'team': team}
        rows.append(dict(player, overallRank=int(rank)))
        bids.append(dict(player, bid=waiver.bid(priced[1], basis='remaining', tier='12-team PPR 1QB')))
    if len(rows) < 10:
        raise ValueError('DK Network waiver list truncated')
    return waiver.overall_to_position(rows), bids


def cbs_facts(page):
    ranks, _ = waiver.parse_cbs(page)
    lines = page.lines[page.lines.index('WAIVER WIRE'):]
    end = lines.index('DST streamers') if 'DST streamers' in lines else len(lines)
    lines = lines[:end]
    cards = [i for i in range(len(lines) - 2)
             if lines[i + 1] in {'QB', 'RB', 'WR', 'TE'} and re.fullmatch('[A-Z]{2,3}', lines[i + 2])]
    if len(cards) != len(ranks):
        raise ValueError('CBS priorities and bid headings disagree')
    bids = []
    for i, j, player in zip(cards, cards[1:] + [len(lines)], ranks):
        context = ''
        surname = re.sub(r'\s+(?:Jr\.?|Sr\.?|II|III|IV)$', '', player['name']).split()[-1]
        for sentence in re.split(r'(?<=[.!?])\s+', ' '.join(lines[i:j])):
            prior_context = context
            context += ' ' + sentence
            match = re.search(r'for (at least |up to )?(\d+(?:-\d+)?) percent of your remaining FAAB', sentence)
            if not match:
                continue
            # Multi-player paragraphs can recommend another player's bid first.
            # An explicit named subject must be this card's player. Pronoun-only
            # recommendations retain the card's subject and format qualification.
            names = [name for name in re.findall(r"\b[A-Z][a-z]+(?:'[A-Za-z]+)?\b", sentence[:match.start()])
                     if name.split("'")[0] not in {'I','He','His','Him','They','Their','It','If','And','But','The','This','That','You','We','Also','For','With','As','At','On','In','Superflex','Fantasy'}]
            if names and names[-1] != surname:
                continue
            operator = {'at least ': 'at-least', 'up to ': 'at-most'}.get(match[1])
            if operator and '-' in match[2]:
                break
            # A later clause can recommend a different Superflex price. It must
            # not relabel the earlier base-format bid matched here.
            bid_context = prior_context + ' ' + sentence[:match.start()]
            tier = 'Superflex / two-QB' if re.search(r'superflex|two-quarterback|two-QB', bid_context, re.I) else 'source base'
            bids.append(dict(player, bid=waiver.bid(match[2], basis='remaining', operator=operator, tier=tier)))
            break
    return ranks, bids


def reviewed_cbs_bids(page, ranks, bids, week):
    """Reconcile bid paragraphs whose named recipients span CBS player cards."""
    path = DATA / f'waiver-source-notes/cbs-2026-week{week}.json'
    if not path.exists():
        return bids
    notes = json.loads(path.read_text())
    by_name = {player['name']: player for player in ranks}
    by_bid = {row['name']: row for row in bids}
    for note in notes:
        matches = [line for line in page.lines if note['anchor'] in line]
        if len(matches) != 1:
            raise ValueError(f'CBS reviewed bid paragraph changed: {note["players"]}')
        tail = matches[0].split(note['anchor'], 1)[1]
        price = re.match(r'(at least |up to )?(\d+(?:-\d+)?) percent of your remaining FAAB', tail)
        if not price or (price[1] and '-' in price[2]):
            raise ValueError(f'CBS reviewed price changed: {note["players"]}')
        op = {'at least ': 'at-least', 'up to ': 'at-most'}.get(price[1])
        native = waiver.bid(price[2], basis='remaining', operator=op, tier=note['tier'])
        for name in note['players']:
            by_bid[name] = dict(by_name[name], bid=native)
    return list(by_bid.values())



def playerprofiler_bids(page, week):
    content = ' '.join(page.lines)
    if (any(phrase in content for phrase in ('top three players at each position',
                                             'top players at each position who are rostered in fewer than 50% of leagues'))
            and not re.search(r'\$\s*\d|\d+(?:-\d+)?% of (?:remaining|annual) FAAB',
                              re.sub(r'\$\d+(?:\.\d+)? per month', '', content))):
        # The playoff edition replaces priced tiers with unnumbered selections.
        # Ownership percentages and "spend what's left" are not numeric bids.
        return []
    if 'a $100 budget' not in ' '.join(page.lines) or 'six-point per passing touchdown' not in ' '.join(page.lines):
        raise ValueError('PlayerProfiler FAAB reference/scoring changed')
    tier = pos = None
    rows = []
    for line in page.lines:
        section = re.fullmatch(rf'Week {week} (Shallow League|Standard Bench|Deep League) Waiver Wire Targets', line)
        if section:
            tier, pos = section[1], None
        if line in {'Quarterback', 'Running Back', 'Wide Receiver', 'Tight End'}:
            pos = {'Quarterback': 'QB', 'Running Back': 'RB', 'Wide Receiver': 'WR', 'Tight End': 'TE'}[line]
        match = re.fullmatch(r'(.+), (.+) \(\d+%(?: rostered)?\) \| \$(\d+(?:-\d+)?)(.*)', line)
        if not match:
            continue
        team = waiver.team_key(match[2])
        if not tier or not pos or not team:
            raise ValueError('PlayerProfiler bid identity/tier unavailable')
        value = waiver.bid(match[3], unit='dollars', tier=tier + ' · PPR, six-point passing TDs')
        if match[4].strip():
            value['sourceText'] = line
        rows.append({'name': match[1], 'position': pos, 'team': team, 'bid': value})
    if len(rows) < 10:
        raise ValueError('PlayerProfiler FAAB list truncated')
    return rows


def fantasyalarm_bids(page, week):
    positions = {'Quarterbacks':'QB', 'Running Backs':'RB', 'Wide Receivers':'WR',
                 'and Yin & Yang Tight End':'TE', 'Tight End':'TE', 'DST':'DST', 'K':'K'}
    pos = player = None
    rows, sections = [], set()
    for line in page.lines:
        section = re.fullmatch(rf'NFL Week {week} Waiver(?: Wire)? (.+)', line)
        if section:
            pos = positions.get(section[1]);player = None
            if pos:sections.add(pos)
            continue
        identity = re.fullmatch(r'(.+?)(?: - |, )(.+?),? Yahoo: \d+% \| ESPN: \d+% \| Sleeper: \d+%', line)
        defense = re.fullmatch(r'(.+) DST, Yahoo: \d+% \| ESPN: \d+% \| Sleeper: \d+%', line)
        if defense:
            team = waiver.team_key(defense[1])
            if pos!='DST' or not team:raise ValueError('Invalid FantasyAlarm defense heading')
            player = {'name':defense[1], 'team':team, 'position':pos}
        elif identity:
            team = waiver.team_key(identity[2].rstrip(','))
            if not pos or not team:raise ValueError('Invalid FantasyAlarm player heading')
            player = {'name':identity[1], 'team':team, 'position':pos}
        elif line.startswith('FAAB:'):
            native = re.fullmatch(r'FAAB: (\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?)%(?: \(.+\))?', line)
            if not native or not player:raise ValueError('Unmatched FantasyAlarm FAAB figure')
            rows.append({**player, 'bid':{**waiver.bid(native[1],tier='source base'), 'sourceText':line}})
            player = None
    if not {'QB','RB','WR','TE','DST'}<=sections or len(rows)<8:
        raise ValueError('FantasyAlarm public FAAB coverage truncated')
    return rows


def fantasylife_bids(page, week):
    pos = player = league = None
    superflex_only = False
    no_bid_leagues = set()
    active = False
    rows, tiers = [], []
    positions = {'Quarterback':'QB','Running Back':'RB','Wide Receiver':'WR','Tight End':'TE'}
    def finish():
        if not player:return
        fmt = 'Superflex' if superflex_only else '1QB' if player['position']=='QB' else 'Full PPR'
        primary = next((b for b in tiers if b['tier']=='Base League (10-12 team) · '+fmt), None)
        if not primary:raise ValueError('FantasyLife public player missing base format bid')
        if superflex_only and no_bid_leagues != {b['tier'].split(' · ')[0] for b in tiers
                                                 if b['tier'].endswith(' · Superflex')}:
            raise ValueError('Superflex-only advice needs observed one-QB No Bid in each priced league')
        value = dict(primary)
        if superflex_only:
            value['sourceText'] = 'Superflex Only; 1-QB: No Bid; ' + primary['sourceText']
        value['alternatives'] = [b for b in tiers if b is not primary]
        rows.append({**player,'bid':value})
    for line in page.lines:
        if line in positions:
            finish();player=None;tiers=[];active=False;league=None;pos=positions[line]
            continue
        identity = re.fullmatch(r'(.+) \| ([A-Z]{2,3})( \(Superflex Only\))?',line)
        if identity and pos:
            finish();team=waiver.team_key(identity[2])
            if not team:raise ValueError('Unknown FantasyLife publisher team')
            if identity[3] and pos!='QB':raise ValueError('Superflex-only label on a non-quarterback')
            player={'name':identity[1],'team':team,'position':pos};tiers=[];active=False;league=None;no_bid_leagues=set()
            superflex_only=bool(identity[3])
        elif pos and re.fullmatch(r'.+ \| [A-Z]{2,3}.*',line):
            raise ValueError('Unknown FantasyLife player qualification')
        elif line=='FAAB Advice:' and player:active=True
        elif active and line in {'Base League (10-12 team):','Large League (14-16 team):'}:
            league=line[:-1]
        elif active and re.match(r'^(1-?QB|Superflex|Standard|Half|Full):',line):
            if superflex_only and line in {'1-QB: No Bid','1QB: No Bid'}:
                if not league:raise ValueError('Qualitative one-QB advice lacks league size')
                no_bid_leagues.add(league)
                continue
            native=re.fullmatch(r'(1-?QB|Superflex|Standard|Half|Full): (\d+(?:\.\d+)?)%',line)
            if not native or not league:raise ValueError('Invalid FantasyLife format-specific price')
            if superflex_only and native[1] in {'1QB','1-QB'}:
                raise ValueError('Numeric one-QB bid contradicts Superflex-only qualification')
            fmt={'Full':'Full PPR','Half':'Half PPR','1-QB':'1QB'}.get(native[1],native[1])
            tiers.append({**waiver.bid(native[2],tier=league+' · '+fmt),'sourceText':line})
        elif active and line.startswith('Guillotine:'):
            native=re.fullmatch(r'Guillotine: (\d+(?:\.\d+)?)%',line)
            if native:tiers.append({**waiver.bid(native[1],tier='Guillotine'),'sourceText':line})
            elif line not in {'Guillotine: No Bid','Guillotine: No Bid OR Minimum Bid Only'}:
                raise ValueError('Unknown FantasyLife Guillotine advice')
            active=False
    finish()
    if len(rows)<5:raise ValueError('FantasyLife public preview truncated')
    return rows


def assemble(directory, week):
    pages, evidence = read_captures(directory, week)
    ranks = {
        'fantasypros': waiver.parse_fantasypros_rank(pages['fantasypros_rank']),
        'rotoballer': waiver.parse_rotoballer_rank(pages['rotoballer_rank']),
        'nfl': waiver.parse_nfl_rank(pages['nfl']),
        'blitz': blitz_ranks(pages['blitz']),
    }
    bids = {
        'fantasypros': waiver.parse_fantasypros_faab(pages['fantasypros_bid']),
        'rotoballer': waiver.parse_rotoballer_faab(pages['rotoballer_bid']),
        'footballguys': waiver.parse_footballguys(pages['footballguys']),
    }
    ranks['cbs'], bids['cbs'] = cbs_facts(pages['cbs'])
    bids['cbs'] = reviewed_cbs_bids(pages['cbs'], ranks['cbs'], bids['cbs'], week)
    if 'dknetwork' in pages:
        ranks['dknetwork'], bids['dknetwork'] = dk_facts(pages['dknetwork'], week)
    if 'playerprofiler' in pages:
        bids['playerprofiler'] = playerprofiler_bids(pages['playerprofiler'], week)
    if 'sharp' in pages:
        ranks['sharp'] = sharp_ranks(pages['sharp'], week)
    if 'fantasyalarm' in pages:
        bids['fantasyalarm'] = fantasyalarm_bids(pages['fantasyalarm'], week)
    if 'fantasylife' in pages:
        bids['fantasylife'] = fantasylife_bids(pages['fantasylife'], week)
    index = waiver.identity_index(DATA / 'raw/2026/players.csv')
    players, sources = {}, []
    for sid, (label, rank_key, bid_key, note) in SOURCES.items():
        keys = list(dict.fromkeys(key for key in (rank_key, bid_key) if key))
        if not all(key in evidence for key in keys):
            continue
        source = {
            'id': sid, 'label': label, 'type': 'expert',
            'rankCount': len(ranks.get(sid, [])), 'faabCount': len(bids.get(sid, [])),
            'publishedAt': evidence[keys[0]]['datePublished'], 'coverageNote': note,
            'capturedAt': max(evidence[key]['capturedAt'] for key in keys),
            'evidence': [evidence[key] for key in keys],
        }
        if rank_key:
            source.update(rankUrl=evidence[rank_key]['url'], rankMethod=waiver.METHOD_POSITION if sid in {'cbs', 'sharp'} else waiver.METHOD_OVERALL)
        if sid == 'blitz' and not ranks[sid]:
            source['coverageNote'] = 'Current article has unnumbered recommendations, not numeric ranks; excluded from ranking publisher counts.'
        if sid == 'playerprofiler' and not bids.get(sid):
            source['coverageNote'] = 'Current playoff article has unnumbered selections and no numeric FAAB; ownership percentages are excluded from both publisher counts.'
        if bid_key:
            source['faabUrl'] = evidence[bid_key]['url']
        if sid in {'fantasypros', 'dknetwork'}:
            source['rankScoring'] = 'PPR'
        sources.append(source)
        for kind, observations in [('rankings', ranks.get(sid, [])), ('faab', bids.get(sid, []))]:
            for row in observations:
                name, pos, team = row['name'], row['position'], row['team']
                if waiver.name_key(name) == 'kennethgainwell' and team == 'TB' and pos == 'RB':
                    name = 'Kenny Gainwell'
                matches = index.get((waiver.name_key(name), pos), [])
                if len(matches) > 1 and team:
                    matches = [item for item in matches if waiver.team_key(item.get('latest_team')) == team]
                matched = matches[0] if len(matches) == 1 else None
                pid = matched.get('gsis_id') if matched else None
                if pos == 'DST':
                    team = team or waiver.team_key(name.replace(' D/ST', '').replace(' DST', '').replace(' Defense', ''))
                key = ('team:dst:' + team if pos == 'DST' and team else pid) or f'name:{pos.lower()}:{waiver.name_key(name)}'
                player = players.setdefault(key, {
                    'id': key, 'playerId': pid, 'name': matched['display_name'] if matched else name,
                    'position': pos, 'team': team or (waiver.team_key(matched.get('latest_team')) if matched else None),
                    'rankings': {}, 'faab': {}, 'identityMethod': 'unique nflverse name and position' if matched else 'publisher name and position',
                    'teamProvenance': 'publisher' if team else 'nflverse player dictionary' if matched else 'unknown',
                })
                if team:
                    if player['teamProvenance'] == 'publisher' and player['team'] != team:
                        raise ValueError(f'Conflicting publisher teams for {name}')
                    player.update(team=team, teamProvenance='publisher')
                if sid in player[kind]:
                    raise ValueError(f'Duplicate source/player {sid}: {name}')
                if kind == 'rankings':
                    player[kind][sid] = {'scope': 'position', **{k: row[k] for k in ('rank', 'method', 'overallRank', 'condition') if k in row}}
                else:
                    player[kind][sid] = row['bid']
    return {
        'season': 2026, 'waiverWeek': week, 'capturedAt': max(s['capturedAt'] for s in sources),
        'sources': sources, 'players': sorted(players.values(), key=lambda item: (item['position'], item['name'])),
        'methodology': 'Verified source-native waiver priorities and FAAB. Missing cells are unavailable. Budget bases and format tiers remain separate.',
    }


def material(snapshot):
    return snapshot['players'], [{k: v for k, v in source.items() if k not in {'capturedAt', 'evidence'}} for source in snapshot['sources']]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--week', type=int)
    cli.add_argument('--html-dir', type=Path)
    cli.add_argument('--urls', type=Path, help='Capture a reviewed JSON URL manifest into a new --html-dir')
    cli.add_argument('--verify-all', action='store_true')
    args = cli.parse_args()
    if args.verify_all:
        for path in sorted(DATA.glob('waivers-2026-week*.json')):
            week = int(path.stem.split('week')[-1])
            print(json.dumps(waiver.validate(json.loads(path.read_text()), week)))
        return
    if not args.week or not args.html_dir:
        cli.error('Provide --week and --html-dir, or --verify-all.')
    if any(int(path.stem.split('week')[-1]) > args.week for path in DATA.glob('waivers-2026-week*.json')):
        cli.error('Historical waiver weeks are immutable once a newer week is published.')
    if args.urls:
        capture_sources(args.html_dir, json.loads(args.urls.read_text()))
    path = DATA / f'waivers-2026-week{args.week}.json'
    snapshot = assemble(args.html_dir, args.week)
    result = waiver.validate(snapshot, args.week)
    changed = not path.exists() or material(json.loads(path.read_text())) != material(snapshot)
    if changed:
        waiver.atomic_write(path, snapshot, args.week)
    print(json.dumps({**result, 'changed': changed}, indent=2))


if __name__ == '__main__':
    main()
