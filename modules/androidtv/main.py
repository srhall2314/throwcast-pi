#!/usr/bin/env python3
"""
The Android TV device module: an Android TV or Google TV on the home network, for its owner's AI. Opens apps and links,
presses the remote's buttons, types, and shows the AI the TV's screen, over ADB (adb.py). It has no tool that runs a
command of the AI's own: ADB can do anything on a TV, so what's sent is always one of the fixed commands in tv.py.
"""
import os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, '/usr/local/share/kyle-pi')
import adb, device_module as dm, tv as T

TV = {'type': 'string', 'description': 'Which TV, by name, when there\'s more than one.', 'maxLength': 60}
LOOK = {'type': 'boolean', 'description': 'true: the answer comes with a picture of the TV just after.'}
ON_THE_TV = 'On the TV: Settings, Device Preferences, About, click Build seven times; then Developer options, USB debugging (or Network debugging) on.'
BLACK = 'The picture is all black: a playing video that can\'t be copied, or a dark screen. The app and what\'s playing are in this answer.'


def answers(fn):
    """A tool whose refusals (this module's own words) reach the AI."""
    def run(a):
        try:
            return fn(a)
        except T.Bad as e:
            raise dm.ToolError('bad_args', str(e))
        except adb.ADBError as e:
            raise dm.ToolError(e.code, str(e))
    return run


class AndroidTV:
    SETTLE = 1.5      # s for the TV to draw what a button did, before a picture
    OPENING = 2       # s for an app to start: Kyle waits 10 s for the whole answer, and a cold start takes most of it

    def __init__(self, m, tvs=None):
        self.m, self.tvs = m, tvs or T.TVs(m.state_dir)
        self.tools()

    def seen(self, c, value, wait=0):
        """The answer with a picture of the TV, and what's open and playing."""
        if not hasattr(dm, 'MAX_PICTURE'):
            raise dm.ToolError('unavailable', 'This Pi\'s Kyle is too old to send a module\'s picture. It updates itself; or run client.update.')
        time.sleep(wait)
        jpeg, black = T.picture(c, dm.MAX_PICTURE)
        return dm.Picture(jpeg, {**value, **T.state(c), **({'note': BLACK} if black else {})})

    def after(self, c, value, a, wait=None):
        if a.get('look'):
            return self.seen(c, value, self.SETTLE if wait is None else wait)
        return value

    def tools(self):
        def tool(action, about, args=None, ttl=30):
            return lambda fn: self.m.tool(action, about, args, ttl)(answers(fn))

        @tool('status', 'The paired TVs: which app is open on each, whether it\'s awake, and what\'s playing. Start here.')
        def status(a):
            out = []
            for t in list(self.tvs.tvs):
                try:
                    out.append({'tv': t['name'], 'model': t.get('model'), **T.state(self.tvs.on(t))})
                except adb.ADBError as e:
                    out.append({'tv': t['name'], 'model': t.get('model'), 'problem': str(e)})
            w = self.tvs.pairing()
            return {'tvs': out, **({'pairing': f'The TV at {w["address"]} is asking. Someone chooses Allow on it, with "Always allow" ticked.'} if w else {}),
                    **({'pairing_problem': self.tvs.error} if self.tvs.error and not w else {}),
                    **({'next': 'androidtv.pair'} if not out and not w else {})}

        @tool('pair', 'Pair with a TV: it asks on its screen, and someone there allows this Pi, within 5 minutes; androidtv.status says when it\'s done. Without an address it looks for TVs first.',
              {'address': {'type': 'string', 'description': 'The TV\'s address on the home network, when it isn\'t found by itself or there are several.', 'maxLength': 15},
               'name': {'type': 'string', 'description': 'What to call it, like "Living room". Left out: its own name.', 'maxLength': 60}})
        def pair(a):
            if a.get('address'):
                address = T.home_address(a['address'])
                if not T.port_open(address):
                    raise dm.ToolError('offline', f'Nothing takes debugging at {address}. {ON_THE_TV}')
            else:
                found = self.tvs.look()
                have = {t['address'] for t in self.tvs.tvs}
                new = [f for f in found if f['address'] not in have]
                ready = [f['address'] for f in new if f['debugging']]
                if not new:
                    raise dm.ToolError('offline', 'No other Android TV answered on this network. Turn it on, or give its address (on the TV: Settings, Network).')
                if not ready:
                    return {'state': 'debugging is off', 'found': [f['address'] for f in new], 'next': ON_THE_TV}
                if len(ready) > 1:
                    return {'state': 'several', 'found': ready, 'next': 'Pair with one, by its address.'}
                address = ready[0]
            self.tvs.pair(address, a.get('name'))
            return {'state': 'waiting', 'address': address, 'next': 'Ask them to choose Allow on the TV, with "Always allow from this computer" ticked, then androidtv.status. A TV that allows this Pi already doesn\'t ask.'}

        @tool('forget', 'Unpair a TV from this Pi. The TV keeps this Pi on its list until its owner revokes it there (Developer options).', {'tv': {**TV, 'required': True}})
        def forget(a):
            t = self.tvs.pick(a.get('tv'))
            self.tvs.forget(t)
            return {'forgotten': t['name']}

        @tool('look', 'A picture of what the TV shows now, with the app and what\'s playing. A playing video may be black in it.', {'tv': TV})
        def look(a):
            return self.seen(self.tvs.on(self.tvs.pick(a.get('tv'))), {})

        @tool('apps', 'The apps on the TV: names androidtv.open knows, and packages for the rest.', {'tv': TV})
        def apps(a):
            return {'apps': [T.called(p) for p in T.apps(self.tvs.on(self.tvs.pick(a.get('tv'))))][:200]}

        @tool('open', 'Open an app, or a link in the app that takes it. It wakes the TV. app "kyle" goes back to the TV\'s Kyle board.',
              {'app': {'type': 'string', 'description': 'A name like youtube, pluto, netflix or kyle, or a package from androidtv.apps. With a link: the app to open it in.', 'maxLength': 120},
               'link': {'type': 'string', 'description': 'Like https://www.youtube.com/watch?v=... or https://pluto.tv/live-tv.', 'maxLength': 1000}, 'look': LOOK, 'tv': TV})
        def open_(a):
            if not a.get('app') and not a.get('link'):
                raise T.Bad('Give an app, a link, or both.')
            package = T.package_for(a['app']) if a.get('app') else None
            c = self.tvs.on(self.tvs.pick(a.get('tv')))
            T.press(c, 'wake')
            T.open_link(c, a['link'], package) if a.get('link') else T.open_app(c, package)
            return self.after(c, {'opened': a.get('link') or T.called(package)}, a, self.OPENING)

        @tool('keys', 'Press buttons on the TV\'s remote, in order. They go to whatever is on screen: look first.',
              {'keys': {'type': 'string', 'description': f'Up to {T.MAX_KEYS}, with spaces, like "down down ok": {", ".join(k for k in T.KEYS if not k.isdigit())}, or 0-9.', 'required': True, 'maxLength': 300},
               'look': LOOK, 'tv': TV})
        def keys(a):
            c = self.tvs.on(self.tvs.pick(a.get('tv')))
            return self.after(c, {'pressed': T.press(c, a.get('keys'))}, a)

        @tool('type', 'Type into the text box that\'s selected on the TV, like a search. Never a password or a card number: the person types those.',
              {'text': {'type': 'string', 'description': 'What to type. Press enter with androidtv.keys.', 'required': True, 'maxLength': 200}, 'look': LOOK, 'tv': TV})
        def type_(a):
            c = self.tvs.on(self.tvs.pick(a.get('tv')))
            T.type_text(c, a.get('text'))
            return self.after(c, {'typed': True}, a)

    def card(self):
        w = self.tvs.pairing()
        if not w:
            return None
        return {'job': f'pair.{int(w["until"])}', 'phase': 'running', 'title': 'Android TV', 'state': 'Allow this Pi on the TV',
                'note': 'The TV is asking. Tick "Always allow from this computer", then choose Allow.', 'brightness': 100}


def main(m=None, tvs=None):
    m = m or dm.Module(folder=HERE)
    t = AndroidTV(m, tvs)
    m.status = t.card
    return m, t


if __name__ == '__main__':
    m, t = main()
    m.serve()
