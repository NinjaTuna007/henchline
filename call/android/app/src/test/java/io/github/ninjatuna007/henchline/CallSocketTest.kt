package io.github.ninjatuna007.henchline

import okhttp3.Interceptor
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** The call's socket leaves signed (its upgrade request passes the signer), and follows no redirect. */
class CallSocketTest {
    private val computer = MockWebServer()
    private val elsewhere = MockWebServer()

    /** Stands for LegacySigner: marks every request that passes it. */
    private val signer = Interceptor { chain ->
        chain.proceed(chain.request().newBuilder().header("X-Henchline-Signature", "signed").build())
    }

    private val dialled = mutableListOf<OkHttpClient>()

    @Before fun start() { computer.start(); elsewhere.start() }

    /** Each client's line is hung up before the servers stop: they wait only a few seconds for an open socket. */
    @After fun stop() {
        dialled.forEach { it.dispatcher.executorService.shutdown(); it.connectionPool.evictAll() }
        computer.shutdown()
        elsewhere.shutdown()
    }

    /** Opens the call socket on `client` and waits for it to open or fail: true when it opened. */
    private fun dial(client: OkHttpClient): Boolean {
        dialled += client
        val settled = CountDownLatch(1)
        var opened = false
        val url = computer.url("/call").toString().replaceFirst("http", "ws")
        val socket = client.newWebSocket(Request.Builder().url(url).build(), object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) { opened = true; settled.countDown() }
            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) { settled.countDown() }
        })
        assertTrue("the socket neither opened nor failed", settled.await(5, TimeUnit.SECONDS))
        socket.cancel()
        return opened
    }

    @Test fun theUpgradeRequestCarriesTheSignature() {
        computer.enqueue(MockResponse().withWebSocketUpgrade(object : WebSocketListener() {}))
        assertTrue(dial(callSocketClient(signer)))
        assertEquals("signed", computer.takeRequest(5, TimeUnit.SECONDS)!!.getHeader("X-Henchline-Signature"))
    }

    /** Why the call's client can't take the signer the way the other clients do: this is the bug of 2026-12-12.
     *  It tests OkHttp, not Henchline: should OkHttp one day run network interceptors on an upgrade, this fails
     *  while the app is fine, and the signer could then go in as on the other clients. */
    @Test fun aNetworkInterceptorIsNotRunOnAnUpgrade() {
        computer.enqueue(MockResponse().withWebSocketUpgrade(object : WebSocketListener() {}))
        assertTrue(dial(OkHttpClient.Builder().addNetworkInterceptor(signer).build()))
        assertNull(computer.takeRequest(5, TimeUnit.SECONDS)!!.getHeader("X-Henchline-Signature"))
    }

    @Test fun aRedirectIsNotFollowedSoNoSignatureGoesElsewhere() {
        computer.enqueue(MockResponse().setResponseCode(307).setHeader("Location", elsewhere.url("/call")))
        elsewhere.enqueue(MockResponse().withWebSocketUpgrade(object : WebSocketListener() {}))
        assertFalse(dial(callSocketClient(signer)))
        assertEquals(1, computer.requestCount)
        assertEquals(0, elsewhere.requestCount)
    }
}
