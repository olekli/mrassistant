"""Drive real Firefox with a new .test-only NSS trust database and native OAuth."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.support.ui import WebDriverWait

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop


def check_browser(proc, ca, password, test="success"):
    assert test == "success"
    url = desktop.lookup(proc)
    with tempfile.TemporaryDirectory(dir=Path.home(), prefix="mra-browser-") as root:
        profile = "sql:" + root
        subprocess.run(
            ["certutil", "-N", "--empty-password", "-d", profile], check=True
        )
        subprocess.run(
            ["certutil", "-d", profile, "-A", "-t", "C,,", "-n", "Lab only", "-i", ca],
            check=True,
        )
        options = webdriver.FirefoxOptions()
        if os.environ.get("MRA_TEST_FIREFOX"):
            options.binary_location = os.environ["MRA_TEST_FIREFOX"]
        for arg in ("-headless", "-profile", root):
            options.add_argument(arg)
        options.accept_insecure_certs = False
        options.set_preference("signon.rememberSignons", False)
        options.set_preference("network.proxy.type", 0)
        options.set_preference("network.captive-portal-service.enabled", False)
        options.set_preference("network.connectivity-service.enabled", False)
        options.set_preference("datareporting.healthreport.uploadEnabled", False)
        service = Service(
            executable_path=os.environ.get(
                "MRA_TEST_GECKODRIVER", "/snap/bin/geckodriver"
            ),
            log_output=os.devnull,
        )
        with webdriver.Firefox(options=options, service=service) as driver:
            driver.set_page_load_timeout(20)
            driver.get(url)
            for stage in ("login", "consent"):
                u = urlsplit(driver.current_url)
                desktop.check(
                    u.scheme == "https"
                    and u.netloc == "login.test"
                    and u.path == "/" + stage,
                    "Expected " + stage + " in Firefox",
                )
                if stage == "login":
                    driver.find_element(By.NAME, "password").send_keys(password)
                else:
                    desktop.check(
                        desktop.ORIGIN in driver.page_source,
                        "Missing origin in consent",
                    )
                driver.find_element(By.CSS_SELECTOR, 'button[value="allow"]').click()
            WebDriverWait(driver, 8).until(
                lambda b: urlsplit(b.current_url).hostname == "127.0.0.1"
            )
            desktop.check(
                urlsplit(driver.current_url).path == "/mrassistant/callback",
                "Callback path mismatch",
            )
            print(
                "Firefox passed password, consent and native callback with verified HTTPS"
            )


if __name__ == "__main__":
    args = desktop.arguments()
    desktop.authorize = check_browser
    try:
        desktop.Client(args).main()
    except RuntimeError as err:
        sys.exit(str(err))
    except Exception as err:
        sys.exit("Firefox check failed · " + type(err).__name__)
