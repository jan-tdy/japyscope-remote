package com.japysoft.japyscope.data.api

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class SettingsValidationTest {
    @Test
    fun formatsCoordinatesWithDecimalPointInAnyLocale() {
        val previous = java.util.Locale.getDefault()
        try {
            for (locale in listOf(java.util.Locale("es", "ES"), java.util.Locale("sk", "SK"))) {
                java.util.Locale.setDefault(locale)
                assertEquals("40.416775", formatCoordinate(40.416775))
                assertEquals("-3.703800", formatCoordinate(-3.7038))
                assertNull(SettingsNumberField.LATITUDE.error(formatCoordinate(40.416775)))
            }
        } finally {
            java.util.Locale.setDefault(previous)
        }
    }

    @Test
    fun acceptsValuesInsideRange() {
        assertNull(SettingsNumberField.LATITUDE.error("37.88"))
        assertNull(SettingsNumberField.LONGITUDE.error(" -4.77 "))
        assertNull(SettingsNumberField.PARK_ALT.error("90"))
        assertNull(SettingsNumberField.PARK_AZ.error("0"))
        assertNull(SettingsNumberField.MIN_DURATION_SECONDS.error("85.2"))
    }

    @Test
    fun rejectsNonNumbersAndBlank() {
        assertEquals("Latitude must be a number.", SettingsNumberField.LATITUDE.error("abc"))
        assertEquals("Elevation must be a number.", SettingsNumberField.ELEVATION_M.error(""))
    }

    @Test
    fun rejectsOutOfRangeWithServerWording() {
        assertEquals(
            "Custom park altitude must be at least 0 and at most 90.",
            SettingsNumberField.PARK_ALT.error("91"),
        )
        assertEquals(
            "Custom park azimuth must be at least 0 and below 360.",
            SettingsNumberField.PARK_AZ.error("360"),
        )
        assertEquals(
            "Latitude must be at least -90 and at most 90.",
            SettingsNumberField.LATITUDE.error("-90.5"),
        )
        assertEquals(
            "Minimum tracked duration must be at least 0 and at most 86400.",
            SettingsNumberField.MIN_DURATION_SECONDS.error("NaN"),
        )
    }
}
