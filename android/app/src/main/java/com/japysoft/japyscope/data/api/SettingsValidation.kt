package com.japysoft.japyscope.data.api

/** A coordinate as the server parses it: always a '.' decimal point, whatever the phone's locale. */
fun formatCoordinate(degrees: Double): String = String.format(java.util.Locale.US, "%.6f", degrees)

/** Client-side mirror of webui/forms.py's SETTINGS_NUMBER_RANGES, for inline
 * feedback before Save. The server stays the authoritative check. */
enum class SettingsNumberField(val label: String, val min: Double, val max: Double, val maxExclusive: Boolean) {
    LATITUDE("Latitude", -90.0, 90.0, false),
    LONGITUDE("Longitude", -180.0, 180.0, false),
    ELEVATION_M("Elevation", -1000.0, 10000.0, false),
    PARK_ALT("Custom park altitude", 0.0, 90.0, false),
    PARK_AZ("Custom park azimuth", 0.0, 360.0, true),
    MIN_DURATION_SECONDS("Minimum tracked duration", 0.0, 86400.0, false),
    ;

    val allowsNegative: Boolean get() = min < 0

    /** The server's error message for [value], or null when it would accept it. */
    fun error(value: String): String? {
        val number = value.trim().toDoubleOrNull() ?: return "$label must be a number."
        val tooHigh = if (maxExclusive) number >= max else number > max
        if (!number.isFinite() || number < min || tooHigh) {
            val upper = if (maxExclusive) "below ${format(max)}" else "at most ${format(max)}"
            return "$label must be at least ${format(min)} and $upper."
        }
        return null
    }

    private fun format(value: Double): String =
        if (value == Math.floor(value)) value.toLong().toString() else value.toString()
}
