"""Downloads give up on a server that stops answering, with an ADARE error."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from adare.webappaccess import download
from adare.webappaccess.exceptions import DownloadError

pytestmark = pytest.mark.unit


def test_a_stalled_download_is_a_download_error(tmp_path):
    session = MagicMock()
    session.get.side_effect = requests.ReadTimeout('slow')
    with patch.object(download, 'WebappLogin') as login, pytest.raises(DownloadError, match='slow'):
        login.return_value.get_django_session.return_value = session
        download.download_experiment('ULID', tmp_path)

    assert session.get.call_args.kwargs['timeout']
