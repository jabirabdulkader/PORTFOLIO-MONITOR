# My Portfolio · Android app

`app/src/main/assets/www/index.html` is the whole app. `MainActivity.kt` is the phone side
(storage, internet, Google Drive backup, Gmail backup, sharing, printing).

Every change in this `android` folder (except the app screens) builds a new APK automatically
(Actions → Build Android app). The APK appears under **Releases** on the repository page.

To change only the app screens: edit `app/src/main/assets/www/index.html` and commit.

## Updating the app screens without a new APK
The app (build 130 and later) downloads `app/src/main/assets/www/index.html` from this repository
when it opens. To publish a change, replace that file and commit; on the phone, restart the app
when it says "New version ready". The file must contain a higher
`<meta name="app-build" content="...">` number than the version on the phone.
Changing only this file does not start an APK build.
