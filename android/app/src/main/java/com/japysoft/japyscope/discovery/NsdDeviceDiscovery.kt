package com.japysoft.japyscope.discovery

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.util.Log
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress

private const val TAG = "NsdDeviceDiscovery"

/** The DNS-SD service type the Pi advertises over mDNS (see install/avahi-japyscope.service). */
const val JAPYSCOPE_SERVICE_TYPE = "_japyscope._tcp."

/** A JapyScope device found on the local network, with its service name resolved to host:port. */
data class JapyDevice(
    val name: String,
    val host: String,
    val port: Int,
)

/**
 * Host string for `http://$host:$port`: the first IPv4 address, else the first non-link-local
 * IPv6 address in brackets, else null. A link-local IPv6 address is unusable without its
 * interface zone, which URLs cannot carry.
 */
internal fun hostForUrl(addresses: List<InetAddress>): String? {
    addresses.firstOrNull { it is Inet4Address }?.hostAddress?.let { return it }
    val v6 = addresses.firstOrNull { it is Inet6Address && !it.isLinkLocalAddress }?.hostAddress
        ?: return null
    return "[${v6.substringBefore('%')}]"
}

/**
 * Browses for `_japyscope._tcp.` services with [NsdManager] and resolves each one found.
 *
 * Holds a Wi-Fi multicast lock for the lifetime of a scan: mDNS announcements and queries are
 * multicast packets, which Android drops for apps unless a multicast lock is held.
 *
 * Resolve requests are serialized because NsdManager only supports one outstanding
 * resolveService() call at a time; concurrent calls fail with FAILURE_ALREADY_ACTIVE.
 */
class NsdDeviceDiscovery(context: Context) {

    private val nsdManager = context.applicationContext
        .getSystemService(Context.NSD_SERVICE) as NsdManager
    private val wifiManager = context.applicationContext
        .getSystemService(Context.WIFI_SERVICE) as WifiManager

    private var multicastLock: WifiManager.MulticastLock? = null
    private var discoveryListener: NsdManager.DiscoveryListener? = null

    // NsdManager calls back on its own thread while start/stop come from the main thread, so the
    // resolve queue and everything tied to the current scan is guarded by [lock].
    private val lock = Any()
    private val resolveQueue = ArrayDeque<NsdServiceInfo>()
    private var resolveInFlight = false
    /** Bumped on every start/stop so a callback from an earlier scan can tell it is stale. */
    private var scanId = 0

    private val _devices = MutableStateFlow<List<JapyDevice>>(emptyList())
    val devices: StateFlow<List<JapyDevice>> = _devices.asStateFlow()

    private val _isScanning = MutableStateFlow(false)
    val isScanning: StateFlow<Boolean> = _isScanning.asStateFlow()

    fun startDiscovery(): Unit = synchronized(lock) {
        if (discoveryListener != null) return@synchronized

        scanId++
        _devices.value = emptyList()
        resolveQueue.clear()
        resolveInFlight = false

        val lock = wifiManager.createMulticastLock("japyscope-nsd-discovery")
        lock.setReferenceCounted(true)
        lock.acquire()
        multicastLock = lock

        val listener = object : NsdManager.DiscoveryListener {
            // stopServiceDiscovery() is asynchronous: an old listener's late callbacks must not touch
            // the state of a scan that was started after it.
            private fun current() = discoveryListener === this

            override fun onDiscoveryStarted(serviceType: String): Unit = synchronized(lock) {
                if (current()) _isScanning.value = true
            }

            override fun onServiceFound(serviceInfo: NsdServiceInfo): Unit = synchronized(lock) {
                if (current() && serviceInfo.serviceType.startsWith("_japyscope")) {
                    enqueueResolve(serviceInfo)
                }
            }

            override fun onServiceLost(serviceInfo: NsdServiceInfo): Unit = synchronized(lock) {
                if (current()) _devices.value = _devices.value.filterNot { it.name == serviceInfo.serviceName }
            }

            override fun onDiscoveryStopped(serviceType: String): Unit = synchronized(lock) {
                if (current()) _isScanning.value = false
            }

            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int): Unit = synchronized(lock) {
                if (!current()) return@synchronized
                Log.w(TAG, "Start discovery failed: $errorCode")
                _isScanning.value = false
                discoveryListener = null
                multicastLock?.let { if (it.isHeld) it.release() }
                multicastLock = null
            }

            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int): Unit = synchronized(lock) {
                Log.w(TAG, "Stop discovery failed: $errorCode")
                if (current()) _isScanning.value = false
            }
        }
        discoveryListener = listener
        nsdManager.discoverServices(JAPYSCOPE_SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, listener)
    }

    fun stopDiscovery(): Unit = synchronized(lock) {
        scanId++
        discoveryListener?.let {
            try {
                nsdManager.stopServiceDiscovery(it)
            } catch (e: IllegalArgumentException) {
                // Listener was already unregistered (e.g. onStartDiscoveryFailed already ran).
                Log.w(TAG, "stopServiceDiscovery: listener not registered", e)
            }
        }
        discoveryListener = null
        resolveQueue.clear()
        resolveInFlight = false
        _isScanning.value = false

        multicastLock?.let { if (it.isHeld) it.release() }
        multicastLock = null
    }

    private fun enqueueResolve(serviceInfo: NsdServiceInfo) {
        resolveQueue.addLast(serviceInfo)
        resolveNext()
    }

    @Suppress("DEPRECATION")
    private fun resolveNext() { // call with [lock] held
        if (resolveInFlight) return
        val next = resolveQueue.removeFirstOrNull() ?: return
        resolveInFlight = true
        val forScan = scanId

        nsdManager.resolveService(next, object : NsdManager.ResolveListener {
            override fun onResolveFailed(serviceInfo: NsdServiceInfo, errorCode: Int): Unit = synchronized(lock) {
                Log.w(TAG, "Resolve failed for ${serviceInfo.serviceName}: $errorCode")
                if (forScan != scanId) return@synchronized
                resolveInFlight = false
                resolveNext()
            }

            override fun onServiceResolved(serviceInfo: NsdServiceInfo): Unit = synchronized(lock) {
                if (forScan != scanId) return@synchronized
                val addresses = if (Build.VERSION.SDK_INT >= 34) {
                    serviceInfo.hostAddresses
                } else {
                    listOfNotNull(serviceInfo.host)
                }
                val host = hostForUrl(addresses)
                if (host != null) {
                    val device = JapyDevice(
                        name = serviceInfo.serviceName,
                        host = host,
                        port = serviceInfo.port,
                    )
                    _devices.value = (_devices.value.filterNot { it.name == device.name }) + device
                }
                resolveInFlight = false
                resolveNext()
            }
        })
    }
}
