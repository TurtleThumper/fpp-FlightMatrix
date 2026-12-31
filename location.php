<?php
// The location FlightMatrix uses, for the Setup and Status pages. It is FPP's own
// setting; the plugin has none. FPP fills in its default when none was ever saved.
function flightmatrixLocation() {
    global $settings, $settingInfos;
    $lat = $settings['Latitude'];
    $lon = $settings['Longitude'];
    $isDefault = floatval($lat) == floatval($settingInfos['Latitude']['default'])
        && floatval($lon) == floatval($settingInfos['Longitude']['default']);
    $link = "<a href='settings.php?tab=Localization'>FPP Settings &gt; Localization</a>";

    echo '<strong>' . htmlspecialchars($lat . ', ' . $lon) . '</strong>'
        . ($isDefault ? ' (Falcon, Colorado)' : '') . ". Change it in $link.";
    if ($isDefault)
        echo "<div class='alert alert-warning'>This is where every new FPP says it is, so you are
            probably seeing aircraft over Falcon, Colorado. Set your own location in FPP Settings.</div>";
}
?>
