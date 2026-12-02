"""
notify.py — audible alerts that play through whatever device the page is
open on (tablet, laptop, desktop) using the browser's own speaker. No
external audio files, no phone/SMS integration, no extra services — this is
pure browser JavaScript (Web Audio API) injected into the page via
st.iframe.

HOW IT WORKS
------------
Browsers refuse to let a web page play sound completely on its own — the
very first sound needs one real tap/click from a person. That's the
"🔊 Enable Sound Alerts" button below. Have the technician tap it once when
they open the tablet/laptop for their shift. After that single tap, the
browser tab is "unlocked" and every later alert — including the ones fired
automatically by Streamlit's auto-refresh in the background — will play
with no further taps needed, for as long as that browser tab stays open.

If the tab is closed and reopened (or the tablet is rebooted), the button
needs to be tapped again — that's a browser security rule, not something
we can code around.

THE ALARM ITSELF
-----------------
While there's an unstarted alarm, `alert_if(...)` is called on every
auto-refresh tick (every 4s on the Technician page). Each call starts a
continuous two-tone siren that runs for up to 65 seconds on its own timer
inside the browser — it doesn't depend on Streamlit refreshing again to
keep going. The moment the technician taps "Start troubleshooting", the
next rerun no longer calls alert_if(...) with a True condition, Streamlit
removes the old iframe from the page, and the siren stops immediately —
even if the 65 seconds hadn't finished yet.

USAGE
-----
    import notify
    notify.sound_unlock_button()           # once, near the top of the page
    ...
    notify.alert_if(len(open_events) > 0)  # call every rerun; sirens while True
"""

import streamlit as st

# How long the continuous siren keeps looping per trigger, in milliseconds.
# It gets re-triggered (and effectively extended) on every auto-refresh tick
# as long as the alarm condition is still true, and is cut short instantly
# the moment the condition goes false (see module docstring).
_ALARM_DURATION_MS = 65_000

_SIREN_JS = f"""
<script>
try {{
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const o = ctx.createOscillator();
    const g = ctx.createGain();
    o.type = 'sawtooth';
    g.gain.value = 0.001;
    g.gain.exponentialRampToValueAtTime(0.28, ctx.currentTime + 0.05);
    o.connect(g);
    g.connect(ctx.destination);
    o.start();

    let high = true;
    const toggle = setInterval(() => {{
        o.frequency.setValueAtTime(high ? 880 : 587, ctx.currentTime);
        high = !high;
    }}, 400);

    setTimeout(() => {{
        clearInterval(toggle);
        g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.1);
        setTimeout(() => {{ o.stop(); ctx.close(); }}, 150);
    }}, {_ALARM_DURATION_MS});
}} catch (e) {{}}
</script>
"""

_TEST_BEEP_JS = """
<script>
try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const o = ctx.createOscillator();
    const g = ctx.createGain();
    o.type = 'square';
    o.frequency.value = 660;
    g.gain.value = 0.3;
    o.connect(g);
    g.connect(ctx.destination);
    o.start();
    o.stop(ctx.currentTime + 0.2);
} catch (e) {}
</script>
"""


def sound_unlock_button(label="🔊 Enable Sound Alerts", key="sound_unlock"):
    """Render once near the top of a page. Shows a button until tapped;
    after that it just shows a small 'sound is on' caption."""
    if st.session_state.get("_sound_unlocked"):
        st.caption("🔊 Sound alerts are ON for this session")
        return
    if st.button(label, key=key, width="stretch", type="primary"):
        st.session_state["_sound_unlocked"] = True
        st.iframe(_TEST_BEEP_JS, height=1)
        st.rerun()


def alert_if(condition: bool):
    """Call this every rerun (e.g. every autorefresh tick). Starts a ~65s
    continuous siren only if `condition` is True AND the user has tapped
    the unlock button this session. When `condition` goes False on a later
    rerun, this simply isn't called with True again, Streamlit drops the
    previous iframe, and the siren is cut off immediately. Safe / silent
    no-op otherwise."""
    if condition and st.session_state.get("_sound_unlocked"):
        st.iframe(_SIREN_JS, height=1)
