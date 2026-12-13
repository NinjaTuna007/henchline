package io.github.ninjatuna007.henchline

import android.app.Application

/** The app's process starting: the request signer and the certificate check learn where the paired computers are
 *  kept (they do nothing unless multi-host is on). */
class HenchlineApp : Application() {
    override fun onCreate() {
        super.onCreate()
        LegacySigner.attach(this)
        PinnedTrust.attach(this)
    }
}
