package com.japysoft.japyscope.data

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationManager
import android.os.Build
import android.os.CancellationSignal
import androidx.core.content.ContextCompat
import kotlin.coroutines.resume
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull

private const val FIX_TIMEOUT_MS = 20_000L

/**
 * A one-shot current-location fix for Settings' "Use this device's location", mirroring the
 * browser webui's navigator.geolocation.getCurrentPosition(). Caller must already hold
 * ACCESS_FINE_LOCATION or ACCESS_COARSE_LOCATION (with only the coarse one, the network provider is
 * used); returns null if no usable provider is enabled or the fix fails/times out.
 */
@SuppressLint("MissingPermission")
@Suppress("DEPRECATION") // requestSingleUpdate(): the only one-shot API below API 30.
suspend fun requestCurrentLocation(context: Context): Location? {
    val manager = context.getSystemService(Context.LOCATION_SERVICE) as LocationManager
    val fine = ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) ==
        PackageManager.PERMISSION_GRANTED
    val provider = when {
        fine && manager.isProviderEnabled(LocationManager.GPS_PROVIDER) -> LocationManager.GPS_PROVIDER
        manager.isProviderEnabled(LocationManager.NETWORK_PROVIDER) -> LocationManager.NETWORK_PROVIDER
        else -> return null
    }

    return withTimeoutOrNull(FIX_TIMEOUT_MS) { suspendCancellableCoroutine<Location?> { continuation ->
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val cancellationSignal = CancellationSignal()
            manager.getCurrentLocation(provider, cancellationSignal, context.mainExecutor) { location ->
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
    } }
}
