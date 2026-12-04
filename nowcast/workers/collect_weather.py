#  Copyright 2013 – present by the SalishSeaCast Project contributors
#  and The University of British Columbia
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
"""SalishSeaCast worker that monitors a mirror of HRDPS files from the ECCC MSC datamart
model_hrdps.west.grib2 service, and moves the expected files into our atmospheric forcing
directory tree.
"""

import logging
import os
import shutil
from pathlib import Path

import arrow
import watchdog.events
import watchdog.observers
from nemo_nowcast import NowcastWorker

from nowcast import lib

NAME = "collect_weather"
logger = logging.getLogger(NAME)


def main():
    """For command-line usage see:

    :command:`python -m nowcast.workers.collect_weather --help`
    """
    worker = NowcastWorker(NAME, description=__doc__)
    worker.init_cli()
    worker.cli.add_argument(
        "forecast",
        choices={"00", "06", "12", "18"},
        help="Name of forecast to collect files for.",
    )
    worker.cli.add_argument(
        "resolution",
        choices={"1km", "2.5km"},
        default="2.5km",
        help="Horizontal resolution of forecast to download files from.",
    )
    worker.cli.add_argument(
        "--backfill",
        action="store_true",
        help=(
            "Move forecast files immediately instead of waiting for downloads. "
            "This is intended for use in recovery from automation failures."
        ),
    )
    worker.cli.add_date_option(
        "--backfill-date",
        default=arrow.now().floor("day").shift(days=-1),
        help="Prior date to collect forecast files for.",
    )
    worker.run(collect_weather, success, failure)
    return worker


def success(parsed_args):
    """
    :param :py:class:`argparse.Namespace` parsed_args:

    :return: Nowcast system message type
    :rtype: str
    """
    forecast_date = arrow.utcnow().shift(hours=-int(parsed_args.forecast))
    logger.info(
        f"{forecast_date.format('YYYY-MM-DD')} {parsed_args.resolution} weather forecast "
        f"{parsed_args.forecast} collection complete"
    )
    return f"success {parsed_args.resolution} {parsed_args.forecast}"


def failure(parsed_args):
    """
    :param :py:class:`argparse.Namespace` parsed_args:

    :return: Nowcast system message type
    :rtype: str
    """
    forecast_date = arrow.utcnow().shift(hours=-int(parsed_args.forecast))
    logger.critical(
        f"{forecast_date.format('YYYY-MM-DD')} {parsed_args.resolution} weather forecast "
        f"{parsed_args.forecast} collection failed"
    )
    return f"failure {parsed_args.resolution} {parsed_args.forecast}"


def collect_weather(parsed_args, config, *args):
    """
    :param :py:class:`argparse.Namespace` parsed_args:
    :param :py:class:`nemo_nowcast.Config` config:

    :return: Nowcast system checklist items
    :rtype: dict
    """
    forecast = parsed_args.forecast
    resolution = parsed_args.resolution.replace("km", " km")
    forecast_yyyymmdd = (
        parsed_args.backfill_date.format("YYYYMMDD")
        if parsed_args.backfill
        else arrow.utcnow().shift(hours=-int(forecast) + 4).format("YYYYMMDD")
    )
    datamart_dir = Path(config["weather"]["download"][resolution]["datamart dir"])
    grib_dir = Path(config["weather"]["download"][resolution]["GRIB dir"])
    grp_name = config["file group"]

    expected_files = _calc_expected_files(
        datamart_dir, forecast, forecast_yyyymmdd, resolution, config
    )

    lib.mkdir(grib_dir / forecast_yyyymmdd, logger, grp_name=grp_name)
    logger.debug(f"created {grib_dir / forecast_yyyymmdd}/")
    lib.mkdir(grib_dir / forecast_yyyymmdd / forecast, logger, grp_name=grp_name)
    logger.debug(f"created {grib_dir / forecast_yyyymmdd/forecast}/")

    if parsed_args.backfill:
        logger.info(
            f"starting to move {parsed_args.backfill_date.format('YYYY-MM-DD')} files from {datamart_dir / forecast}/"
        )
        for expected_file in expected_files:
            _move_file(expected_file, grib_dir / forecast_yyyymmdd / forecast, grp_name)
    else:
        handler = _GribFileEventHandler(
            expected_files, grib_dir / forecast_yyyymmdd / forecast, grp_name
        )
        observer = watchdog.observers.Observer()
        observer.schedule(handler, datamart_dir / forecast, recursive=True)
        logger.info(f"starting to watch for files in {datamart_dir/forecast}/")
        observer.start()
        while expected_files:
            # We need to have a timeout on the observer thread so that the status
            # of the expected files set gets checked, otherwise the worker never
            # finishes because the main thread is blocked by the observer thread.
            observer.join(timeout=1)
        observer.stop()
        observer.join()
    logger.info(
        f"finished collecting files from {datamart_dir/forecast}/ to "
        f"{grib_dir / forecast_yyyymmdd / forecast}/"
    )

    checklist = {
        f"{forecast} {resolution.replace(' km', 'km')}": os.fspath(
            grib_dir / forecast_yyyymmdd / forecast
        )
    }
    return checklist


def _calc_expected_files(datamart_dir, forecast, forecast_yyyymmdd, resolution, config):
    """
    :param :py:class:`pathlib.Path` datamart_dir:
    :param str forecast:
    :param str forecast_yyyymmdd:
    :param str resolution:
    :param :py:class:`nemo_nowcast.Config` config:

    :return: HRDPS file paths that are expected in the forecast mirror tree
    :rtype: set
    """
    forecast_duration = config["weather"]["download"][resolution]["forecast duration"]
    var_names = config["weather"]["download"][resolution]["variables"]
    # 2.5km config has collections of 3 names per var, 1km has just MSC var name
    msc_var_names = [
        var_name[0] if resolution == "2.5 km" else var_name for var_name in var_names
    ]
    file_template = config["weather"]["download"][resolution]["ECCC file template"]
    expected_files = set()
    for hour in range(forecast_duration):
        forecast_hour = f"{hour+1:03d}"
        var_files = {
            file_template.format(
                variable=var,
                date=forecast_yyyymmdd,
                forecast=forecast,
                hour=forecast_hour,
            )
            for var in msc_var_names
        }
        expected_files.update(
            {
                datamart_dir / forecast / f"{forecast_hour}" / var_file
                for var_file in var_files
            }
        )
    logger.debug(
        f"calculated set of expected file paths for {resolution} {forecast_yyyymmdd}/{forecast}"
    )
    return expected_files


def _move_file(expected_file, grib_forecast_dir, grp_name):
    """
    :param :py:class:`pathlib.Path` expected_file:
    :param :py:class:`pathlib.Path` grib_forecast_dir:
    :param str grp_name:
    """
    grib_hour_dir = grib_forecast_dir / expected_file.parent.stem
    lib.mkdir(grib_hour_dir, logger, grp_name=grp_name)
    shutil.move(expected_file, grib_hour_dir)
    logger.debug(f"moved {expected_file} to {grib_hour_dir}/")


class _GribFileEventHandler(watchdog.events.FileSystemEventHandler):
    """watchdog file system event handler that detects completion of HRDPS file downloads
    when the file metadata attributes are updated at the end of downloading, and moves the
    .grib2 files to the atmospheric forcing tree.
    """

    def __init__(self, expected_files, grib_forecast_dir, grp_name):
        super().__init__()
        self.expected_files = expected_files
        self.grib_forecast_dir = grib_forecast_dir
        self.grp_name = grp_name

    def on_attrib(self, event):
        super().on_attrib(event)
        if Path(event.src_path) in self.expected_files:
            expected_file = Path(event.src_path)
            _move_file(expected_file, self.grib_forecast_dir, self.grp_name)
            self.expected_files.remove(expected_file)


if __name__ == "__main__":
    main()  # pragma: no cover
