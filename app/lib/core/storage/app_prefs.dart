import 'package:shared_preferences/shared_preferences.dart';

/// Persistent local connection preferences shared with Android native ShareActivity.
/// Note: shared_preferences automatically adds a "flutter." prefix on Android,
/// so "server_url" is stored as "flutter.server_url" in FlutterSharedPreferences.
class AppPrefs {
  static const _kServerUrl = 'server_url';
  static const _kAccessToken = 'access_token';

  final SharedPreferences _prefs;

  AppPrefs(this._prefs);

  String get serverUrl => (_prefs.getString(_kServerUrl) ?? '').trim();
  String get accessToken => (_prefs.getString(_kAccessToken) ?? '').trim();

  bool get isConfigured => serverUrl.isNotEmpty && accessToken.isNotEmpty;

  Future<void> saveConnection({
    required String serverUrl,
    required String accessToken,
  }) async {
    final normalized = serverUrl.trim().replaceAll(RegExp(r'/+$'), '');
    await _prefs.setString(_kServerUrl, normalized);
    await _prefs.setString(_kAccessToken, accessToken.trim());
  }
}
