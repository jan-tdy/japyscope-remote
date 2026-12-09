package com.japysoft.japyscope.discovery

import java.net.InetAddress
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class HostForUrlTest {
    private val linkLocal6 = InetAddress.getByName("fe80:0:0:0:1:2:3:4")
    private val global6 = InetAddress.getByName("2001:db8:0:0:1:2:3:4")
    private val v4 = InetAddress.getByName("192.168.1.50")

    @Test
    fun prefersIpv4OverIpv6() {
        assertEquals("192.168.1.50", hostForUrl(listOf(linkLocal6, v4)))
    }

    @Test
    fun bracketsGlobalIpv6WhenNoIpv4() {
        assertEquals("[2001:db8:0:0:1:2:3:4]", hostForUrl(listOf(linkLocal6, global6)))
    }

    @Test
    fun nullForLinkLocalIpv6Only() {
        assertNull(hostForUrl(listOf(linkLocal6)))
    }

    @Test
    fun nullWhenNoAddresses() {
        assertNull(hostForUrl(emptyList()))
    }
}
