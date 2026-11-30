package com.japysoft.japyscope.data

import android.annotation.SuppressLint
import android.content.Context
import android.location.Location
import android.location.LocationManager
import android.os.Build
import android.os.CancellationSignal
import java.util.concurrent.Executors
import kotlin.coroutines.resume
import kotlinx.coroutines.suspendCancellableCoroutine

/**
 * A one-shot current-location fix for Settings' "Use this device's location", mirroring the
 * browser webui's navigator.geolocation.getCurrentPosition(). Caller must already hold
 * ACCESS_FINE_LOCATION; returns null if no provider is enabled or the fix fails/times out.
 */
@SuppressLint("MissingPermission")
@Suppress("DEPRECATION") // requestSingleUpdate(): the only one-shot API below API 30.
suspend fun requestCurrentLocation(context: Context): Location? {
    val manager = context.getSystemService(Context.LOCATION_SERVICE) as LocationManager
    val provider = when {
        manager.isProviderEnabled(LocationManager.GPS_PROVIDER) -> LocationManager.GPS_PROVIDER
        manager.isProviderEnabled(LocationManager.NETWORK_PROVIDER) -> LocationManager.NETWORK_PROVIDER
        else -> return null
    }

    return suspendCancellableCoroutine { continuation ->
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val cancellationSignal = CancellationSignal()
            manager.getCurrentLocation(provider, cancellationSignal, Executors.newSingleThreadExecutor()) { location ->
                if (continuation.isActive) continuation.resume(location)
            }
            continuation.invokeOnCancellation { cancellationSignal.cancel() }
        } else {
            val listener = object : android.location.LocationListener {
                override fun onLocationChanged(location: Location) {
                    manager.removeUpdates(this)
                    if (continuation.isActive) continuation.resume(location)
                }
            }
            manager.requestSingleUpdate(provider, listener, context.mainLooper)
            continuation.invokeOnCancellation { manager.removeUpdates(listener) }
        }
    }
}
