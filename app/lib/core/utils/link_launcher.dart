import 'package:url_launcher/url_launcher.dart';

class LinkLauncher {
  /// Launch a Bilibili video directly at the exact second inside Bilibili App,
  /// automatically falling back to web URL with `?t=` if the app is not installed.
  static Future<bool> openBilibiliAt(String bvid, int seconds) async {
    final safeSec = seconds < 0 ? 0 : seconds;
    final deepLink = Uri.parse(
      'bilibili://video/$bvid?start_progress=${safeSec * 1000}',
    );
    try {
      if (await canLaunchUrl(deepLink)) {
        final ok = await launchUrl(deepLink, mode: LaunchMode.externalApplication);
        if (ok) return true;
      }
    } catch (_) {
      // Fall through to web URL
    }

    final webUri = Uri.parse('https://www.bilibili.com/video/$bvid?t=$safeSec');
    return launchUrl(webUri, mode: LaunchMode.externalApplication);
  }

  static Future<bool> openExternalUrl(String rawUrl) async {
    final uri = Uri.tryParse(rawUrl);
    if (uri == null) return false;
    return launchUrl(uri, mode: LaunchMode.externalApplication);
  }
}
