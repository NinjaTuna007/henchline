package io.github.ninjatuna007.henchline

import okhttp3.Interceptor
import okhttp3.OkHttpClient
import java.util.concurrent.TimeUnit

/**
 * The client the call's socket to the computer is opened with (CallService).
 *
 * The signer goes in as an application interceptor, not a network one as on the other clients: OkHttp runs no
 * network interceptors on a WebSocket upgrade, so the call socket went out unsigned and a signed-only computer
 * refused it (2026-12-12). An application interceptor signs once, for the address asked for, so this client follows
 * no redirect: the call's address never redirects, and a signature must not travel to another address if one did.
 *
 * OkHttp hangs up when one ping goes unanswered for a whole interval. At 5 s a phone locked for a while (Wi-Fi
 * power save, the VPN app throttled) lost the line every 10-60 s, and talkback with it (2026-11-21 19:12-19:18:
 * 13 drops). 15 s rides out those stalls; a line that is really dead still goes within 15-30 s and is redialled.
 */
fun callSocketClient(signer: Interceptor, trust: PinnedTrust = PinnedTrust.paired): OkHttpClient = computerClient(trust) {
    pingInterval(15, TimeUnit.SECONDS).addInterceptor(signer).followRedirects(false).followSslRedirects(false)
}
