V50 OUTLOOK FIX

The previous version crashed at startup because msal was not installed in the production
system virtual environment. This version makes Outlook support optional at startup.

RECOMMENDED:
1. Extract this ZIP over a NEW copy of the production system, or replace the files.
2. In C:\production_andon open Command Prompt.
3. Activate the virtual environment:
   venv\Scripts\activate
4. Install Outlook support:
   python -m pip install --upgrade msal requests
   OR double-click INSTALL_OUTLOOK_SUPPORT.bat
5. Restart Streamlit.
6. Admin -> Mail Alerts -> Outlook.com / Microsoft Graph.
7. Enter the Microsoft Application (Client) ID.
8. Click Connect Outlook.
9. Open the displayed Microsoft verification URL from any PC/phone.
10. Enter the displayed code, sign in to personal Outlook, and approve Mail.Send.
11. Return to the production system and click Finish Outlook connection.
12. Send a test email.

IMPORTANT:
Even if MSAL is not installed, the main dashboard and other pages will now load.
Only the Outlook connection operation will request installation of MSAL.
