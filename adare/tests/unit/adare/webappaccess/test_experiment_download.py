"""`adare web download experiment`: from the server's answer to the files in the project."""

from unittest.mock import patch

import pytest

from adare.backend.experiment.commands import load
from adare.backend.experiment.commands.load import experiment_download
from adare.backend.experiment.exceptions import ExperimentAlreadyExistsError
from adare.core.dto.web import DownloadExperimentRequest
from adare.database.api.base import ProjectDatabaseApi
from adare.database.models.project_models import Experiment
from adare.services.web_service import WebService
from adare.webappaccess import download

pytestmark = pytest.mark.unit

ULID = '01KYMNJDBDCX3EHAZ9PN2ERXK5'


@pytest.fixture
def project(tmp_path):
    (tmp_path / 'experiments').mkdir()
    with patch.object(load, 'is_logged_in', return_value=True), patch.object(download, 'WebappLogin') as login:
        answer = login.return_value.get_django_session.return_value.get.return_value.__enter__.return_value
        answer.status_code = 200
        answer.json.return_value = {'name': 'exp', 'metadata_file': 'x/metadata.yml', 'playbook_file': 'x/playbook.yml'}
        with patch.object(download, 'download_from_session', lambda url, path, session: path.write_text(url)):
            yield tmp_path


def test_the_files_arrive_in_the_project(project):
    experiment_download(project, ULID)
    assert (project / 'experiments' / 'exp' / 'playbook.yml').read_text() == 'x/playbook.yml'


def test_a_known_experiment_is_refused(project):
    with ProjectDatabaseApi(project) as db:
        db._session.add(Experiment(id=ULID, name='exp', sha256='0' * 64))
        db._session.commit()
    with pytest.raises(ExperimentAlreadyExistsError, match=ULID):
        experiment_download(project, ULID)
    result = WebService().download_experiment(DownloadExperimentRequest(project_path=project, ulid=ULID))
    assert not result.success and 'already exists' in result.error.message
