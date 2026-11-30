DECLARE @StartDate DATE = '2026-01-01';
DECLARE @EndDate   DATE = '2026-12-31';

/*========================================
CLEAN CLIENT MAPPING
========================================*/
IF OBJECT_ID('tempdb..##ClientMapping_CLEAN') IS NOT NULL
    DROP TABLE ##ClientMapping_CLEAN;

SELECT
    UPPER(LTRIM(RTRIM(RawClient))) AS RawClient,
    MAX(NULLIF(LTRIM(RTRIM(StandardizedClient)), '')) AS StandardizedClient
INTO ##ClientMapping_CLEAN
FROM ##ClientMapping
GROUP BY UPPER(LTRIM(RTRIM(RawClient)));

CREATE CLUSTERED INDEX IX_ClientMapping_CLEAN
    ON ##ClientMapping_CLEAN (RawClient);

/*========================================
CLEAN LOCATION MAPPING
========================================*/
IF OBJECT_ID('tempdb..##LocationMapping_CLEAN') IS NOT NULL
    DROP TABLE ##LocationMapping_CLEAN;

SELECT
    UPPER(LTRIM(RTRIM(CodingLocation))) AS CodingLocation,
    MAX(NULLIF(LTRIM(RTRIM(Vendor_Location)), '')) AS Vendor_Location
INTO ##LocationMapping_CLEAN
FROM ##LocationMapping
GROUP BY UPPER(LTRIM(RTRIM(CodingLocation)));

CREATE CLUSTERED INDEX IX_LocationMapping_CLEAN
    ON ##LocationMapping_CLEAN (CodingLocation);

/*========================================
BASE MRM DATA
========================================*/
;WITH BaseData AS (

    SELECT
        Client,
        GCM_BUSINESS_SEGMENT,
        BUSINESS_FUNCTION,
        GCM_BUSS_FUNC_NAME,
        rptReviewType,
        IsUHC,
        GCM_PROJECT_YEAR,
        rptCodingLocation,
        CompletedDate,
        GCM_PROJ_CONTENT_BARCODE,
        MinutesInCharts,
        Page_Count,
        NO_OF_DXS,
        NO_OF_Encounters
    FROM Reports.ChartOps_CoderReportDataSnapshot
    WHERE GCM_PROJECT_YEAR < 2024
      AND BUSINESS_FUNCTION <> 'Coder QA'

    UNION ALL

    SELECT
        Client,
        GCM_BUSINESS_SEGMENT,
        BUSINESS_FUNCTION,
        GCM_BUSS_FUNC_NAME,
        rptReviewType,
        IsUHC,
        GCM_PROJECT_YEAR,
        rptCodingLocation,
        CompletedDate,
        GCM_PROJ_CONTENT_BARCODE,
        MinutesInCharts,
        Page_Count,
        NO_OF_DXS,
        NO_OF_Encounters
    FROM Reports.CoderReportData WITH (NOLOCK)
    WHERE GCM_PROJECT_YEAR >= 2024
      AND BUSINESS_FUNCTION <> 'Coder QA'
),

/*========================================
MRM
========================================*/
MRM AS (
    SELECT 
        'MRM Volume' AS [Volume_Source],

        CASE
            WHEN NULLIF(LTRIM(RTRIM(rd.Client)), '') IS NULL
                THEN 'UNKNOWN CLIENT (MRM SOURCE NULL)'
            WHEN cm.StandardizedClient IS NULL
                THEN LTRIM(RTRIM(rd.Client))
            ELSE cm.StandardizedClient
        END AS Client,

        rd.GCM_BUSINESS_SEGMENT AS Segment,

        CASE rd.rptReviewType
            WHEN 'HCR' THEN 'HCR'
            WHEN 'CRPL' THEN 'CR'
            WHEN 'CR' THEN 'CR'
            WHEN 'RACCR' THEN 'CR'
            WHEN 'HOUSECALLS' THEN 'HouseCalls'
            WHEN 'ACARADV' THEN 'RADV'
            WHEN 'PAF' THEN 'IOA'
            WHEN 'HCRPL' THEN 'HCR'
            WHEN 'CV' THEN 'CV'
            WHEN 'CVQA' THEN 'CVQA'
            ELSE rd.rptReviewType
        END AS Program,

        CASE rd.rptReviewType
            WHEN 'HCR' THEN 'HCR'
            WHEN 'CRPL' THEN 'PHY'
            WHEN 'CR' THEN 'PHY'
            WHEN 'RACCR' THEN 'PHY'
            WHEN 'HOUSECALLS' THEN 'HouseCalls'
            WHEN 'ACARADV' THEN 'PHY'
            WHEN 'PAF' THEN 'IOA'
            WHEN 'HCRPL' THEN 'HCR'
            WHEN 'CV' THEN 'CV'
            WHEN 'CVQA' THEN 'CVQA'
            ELSE rd.rptReviewType
        END AS Review_Type,

        rd.IsUHC,

        CASE rd.BUSINESS_FUNCTION
            WHEN '2Target' THEN 'Target Review'
            WHEN '3Target' THEN 'Target Review'
            WHEN 'Coding' THEN 'Blind Review'
            WHEN 'AI Enabled HCC Coding' THEN 'AI Enabled HCC Coding'
            WHEN 'SLR' THEN 'Blind Review'
            WHEN 'CV' THEN 'CV'
            WHEN 'CVQA' THEN 'CVQA'
            ELSE rd.BUSINESS_FUNCTION
        END AS [Coding Type],

        CASE rd.GCM_BUSS_FUNC_NAME
            WHEN 'SLR_OS' THEN 'Target Review'
            WHEN 'AIER' THEN '1AIER'
            WHEN 'Coding' THEN 'Coding - Blind Review'
            WHEN '1AIER' THEN '1AIER'
            WHEN '3AIER' THEN '3AIER'
            WHEN 'SLR' THEN 'SLR - Blind Review'
            WHEN 'CV' THEN 'CV'
            WHEN 'CVQA' THEN 'CVQA'
            ELSE ISNULL(rd.GCM_BUSS_FUNC_NAME, 'NULL')
        END AS [Coding Iterations],

        rd.GCM_PROJECT_YEAR AS [Project_Year],

        COALESCE(
            NULLIF(LTRIM(RTRIM(lm.Vendor_Location)), ''),
            NULLIF(LTRIM(RTRIM(rd.rptCodingLocation)), ''),
            'UNMAPPED / BLANK SOURCE LOCATION'
        ) AS Location,

        CAST(rd.CompletedDate AS DATE) AS CodeDate,

        COUNT(rd.GCM_PROJ_CONTENT_BARCODE) AS ChartCount,
        SUM(ISNULL(rd.MinutesInCharts, 0)) / 60.0 AS HrsInChart

    FROM BaseData rd
    LEFT JOIN ##ClientMapping_CLEAN cm
        ON cm.RawClient = UPPER(LTRIM(RTRIM(ISNULL(rd.Client, ''))))
    LEFT JOIN ##LocationMapping_CLEAN lm
        ON lm.CodingLocation = UPPER(LTRIM(RTRIM(ISNULL(rd.rptCodingLocation, ''))))

    WHERE rd.rptReviewType IN ('CR','HCR','CRPL','HCRPL','PAF','HOUSECALLS','RACCR','ACARADV','CV','CVQA')
      AND rd.GCM_BUSINESS_SEGMENT IN ('MCARE','ACA','MCAID')
      AND rd.CompletedDate >= @StartDate
      AND rd.CompletedDate < DATEADD(DAY, 1, @EndDate)

    GROUP BY
        CASE
            WHEN NULLIF(LTRIM(RTRIM(rd.Client)), '') IS NULL
                THEN 'UNKNOWN CLIENT (MRM SOURCE NULL)'
            WHEN cm.StandardizedClient IS NULL
                THEN LTRIM(RTRIM(rd.Client))
            ELSE cm.StandardizedClient
        END,
        rd.GCM_BUSINESS_SEGMENT,
        rd.BUSINESS_FUNCTION,
        rd.GCM_BUSS_FUNC_NAME,
        rd.rptReviewType,
        rd.IsUHC,
        rd.GCM_PROJECT_YEAR,
        COALESCE(
            NULLIF(LTRIM(RTRIM(lm.Vendor_Location)), ''),
            NULLIF(LTRIM(RTRIM(rd.rptCodingLocation)), ''),
            'UNMAPPED / BLANK SOURCE LOCATION'
        ),
        CAST(rd.CompletedDate AS DATE)
),

/*========================================
GAMMA
========================================*/
EligibleGammaRules AS (
    SELECT 
        GammaRuleId,
        ClientName,
        InformedReview_QA1,
        InformedReview_QA2,
        DVQAQueue
    FROM ClaimRobot.GammaRule
    WHERE InformedReview_QA1 = 1
       OR InformedReview_QA2 = 1
       OR DVQAQueue = 1
),

GammaBase AS (
    SELECT
        'Gamma Volume' AS [Volume_Source],

        CASE
            WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL
                THEN 'UNKNOWN CLIENT (GAMMA SOURCE NULL)'
            WHEN cm.StandardizedClient IS NULL
                THEN LTRIM(RTRIM(p.ClientName))
            ELSE cm.StandardizedClient
        END AS Client,

        'MCARE' AS Segment,

        CASE
            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Aetna'
                AND (r.InformedReview_QA1 = 1 OR r.InformedReview_QA2 = 1)
                THEN 'SV'

            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Aetna'
                AND r.DVQAQueue = 1
                THEN 'DVQA'

            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Elevance'
                AND (r.InformedReview_QA1 = 1 OR r.InformedReview_QA2 = 1)
                THEN 'Informed_Audit'

            ELSE p.Program
        END AS Program,

        CASE
            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Aetna'
                AND (r.InformedReview_QA1 = 1 OR r.InformedReview_QA2 = 1)
                THEN 'SV'

            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Aetna'
                AND r.DVQAQueue = 1
                THEN 'DVQA'

            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Elevance'
                AND (r.InformedReview_QA1 = 1 OR r.InformedReview_QA2 = 1)
                THEN 'Informed_Audit'

            ELSE p.WorkItemType
        END AS Review_Type,

        CAST(NULL AS INT) AS IsUHC,

        CASE
            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Aetna'
                AND (r.InformedReview_QA1 = 1 OR r.InformedReview_QA2 = 1)
                THEN 'SV'

            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Aetna'
                AND r.DVQAQueue = 1
                THEN 'DVQA'

            WHEN
                CASE
                    WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                    WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                    ELSE cm.StandardizedClient
                END = 'Elevance'
                AND (r.InformedReview_QA1 = 1 OR r.InformedReview_QA2 = 1)
                THEN 'Informed_Audit'

            ELSE p.WorkItemType
        END AS [Coding Type],

        'Coding - Blind Review' AS [Coding Iterations],
        p.ProjectYear AS [Project_Year],

        COALESCE(
            NULLIF(LTRIM(RTRIM(lm.Vendor_Location)), ''),
            NULLIF(LTRIM(RTRIM(p.AuditorLocation)), ''),
            'UNMAPPED / BLANK SOURCE LOCATION'
        ) AS Location,

        CAST(p.WorkItemEndDate AS DATE) AS CodeDate,

        ISNULL(p.CountWorkItems, 0) AS ChartCount,
        ISNULL(p.MinutesAuditorWorked, 0) / 60.0 AS HrsInChart

    FROM [Kosmos].[GammaSuite].[GammaSuiteReporting_ProductionByUser] p
    INNER JOIN EligibleGammaRules r
        ON p.GammaRuleId = r.GammaRuleId
    LEFT JOIN ##ClientMapping_CLEAN cm
        ON cm.RawClient = UPPER(LTRIM(RTRIM(ISNULL(p.ClientName, ''))))
    LEFT JOIN ##LocationMapping_CLEAN lm
        ON lm.CodingLocation = UPPER(LTRIM(RTRIM(ISNULL(p.AuditorLocation, ''))))
    WHERE p.WorkItemEndDate >= @StartDate
      AND p.WorkItemEndDate < DATEADD(DAY, 1, @EndDate)

    /* Optional safer family-level filter if you need it later:
       AND (
            CASE
                WHEN NULLIF(LTRIM(RTRIM(p.ClientName)), '') IS NULL THEN NULL
                WHEN cm.StandardizedClient IS NULL THEN LTRIM(RTRIM(p.ClientName))
                ELSE cm.StandardizedClient
            END
       ) IN ('Aetna', 'Elevance')
    */
),

GammaAgg AS (
    SELECT
        [Volume_Source],
        Client,
        Segment,
        Program,
        IsUHC,
        [Coding Type],
        [Coding Iterations],
        [Project_Year],
        Location,
        CodeDate,
        SUM(ISNULL(ChartCount, 0)) AS ChartCount,
        SUM(ISNULL(HrsInChart, 0)) AS HrsInChart
    FROM GammaBase
    GROUP BY
        [Volume_Source],
        Client,
        Segment,
        Program,
        IsUHC,
        [Coding Type],
        [Coding Iterations],
        [Project_Year],
        Location,
        CodeDate
),

/*========================================
EPISOURCE
========================================*/
Episource AS (
    SELECT
        'Episource Volume' AS [Volume_Source],

        CASE
            WHEN NULLIF(LTRIM(RTRIM(s.ClientName)), '') IS NULL
                THEN 'UNKNOWN CLIENT (EPISOURCE SOURCE NULL)'
            WHEN cm.StandardizedClient IS NULL
                THEN LTRIM(RTRIM(s.ClientName))
            ELSE cm.StandardizedClient
        END AS Client,

        s.Program AS Segment,
        s.ChartType AS Program,
        CAST(NULL AS INT) AS IsUHC,

        CASE 
            WHEN s.CodingScope IS NULL THEN 'Blind Review'
            WHEN s.CodingScope IN (
                'Others','MA Yearly – DataRap','ACA','MA Enc',
                'MA Yearly – Salesforce','HEDIS','Medicaid',
                'Data Entry','Single Encounter'
            ) THEN 'Blind Review'
            ELSE s.CodingScope
        END AS [Coding Type],

        CASE 
            WHEN s.CodeCaptureMethodology IS NULL THEN 'Blind Review'
            ELSE s.CodeCaptureMethodology
        END AS [Coding Iterations],

        'PHY' AS [Review_Type],

        s.ProjectYear AS [Project_Year],
        COALESCE(NULLIF(LTRIM(RTRIM(s.CodingLocation)), ''), 'UNMAPPED / BLANK SOURCE LOCATION') AS Location,
        CAST(s.L1FinsihTimestamp AS DATE) AS CodeDate,

        SUM(ISNULL(s.ChartCount, 0)) AS ChartCount,
        SUM(ISNULL(s.L1ActiveSessionTimeSec, 0)) / 3600.0 AS HrsInChart

    FROM KOSMOS.Ireland.vwEpisourceCodingSummary s WITH (NOLOCK)
    LEFT JOIN ##ClientMapping_CLEAN cm
        ON cm.RawClient = UPPER(LTRIM(RTRIM(ISNULL(s.ClientName, ''))))
    WHERE s.[Status] IN ('3 - L1 Complete','9 - Delivered','8 - Ready to Deliver')
      AND s.L1User <> 'NLP System User'
      AND s.L1FinsihTimestamp >= @StartDate
      AND s.L1FinsihTimestamp < DATEADD(DAY, 1, @EndDate)
    GROUP BY
        CASE
            WHEN NULLIF(LTRIM(RTRIM(s.ClientName)), '') IS NULL
                THEN 'UNKNOWN CLIENT (EPISOURCE SOURCE NULL)'
            WHEN cm.StandardizedClient IS NULL
                THEN LTRIM(RTRIM(s.ClientName))
            ELSE cm.StandardizedClient
        END,
        s.Program,
        s.ChartType,
        CASE 
            WHEN s.CodingScope IS NULL THEN 'Blind Review'
            WHEN s.CodingScope IN (
                'Others','MA Yearly – DataRap','ACA','MA Enc',
                'MA Yearly – Salesforce','HEDIS','Medicaid',
                'Data Entry','Single Encounter'
            ) THEN 'Blind Review'
            ELSE s.CodingScope
        END,
        CASE 
            WHEN s.CodeCaptureMethodology IS NULL THEN 'Blind Review'
            ELSE s.CodeCaptureMethodology
        END,
        s.ProjectYear,
        COALESCE(NULLIF(LTRIM(RTRIM(s.CodingLocation)), ''), 'UNMAPPED / BLANK SOURCE LOCATION'),
        CAST(s.L1FinsihTimestamp AS DATE)
),

/*========================================
STANDARDIZE COLUMNS FOR UNION
========================================*/
AllVolume AS (
    SELECT
        [Volume_Source],
        Client,
        Segment,
        Program,
        [Coding Type],
        [Coding Iterations],
        Location,
        [Project_Year],
        ChartCount,
        HrsInChart
    FROM MRM

    UNION ALL

    SELECT
        [Volume_Source],
        Client,
        Segment,
        Program,
        [Coding Type],
        [Coding Iterations],
        Location,
        [Project_Year],
        ChartCount,
        HrsInChart
    FROM GammaAgg

    UNION ALL

    SELECT
        [Volume_Source],
        Client,
        Segment,
        Program,
        [Coding Type],
        [Coding Iterations],
        Location,
        [Project_Year],
        ChartCount,
        HrsInChart
    FROM Episource
)

/*========================================
FINAL — KEEP ALL VOLUME
- No WHERE HrsInChart > 0
- CPH becomes NULL when total hours = 0
========================================*/
SELECT
    @StartDate AS Period_Start,
    @EndDate   AS Period_End,

    [Volume_Source],
    Client,
    Segment,
    Program,
    [Coding Type],
    [Coding Iterations],
    Location,
    [Project_Year],

    SUM(ISNULL(ChartCount, 0)) AS ChartCount,
    SUM(ISNULL(HrsInChart, 0)) AS HrsInChart,

    CAST(SUM(ISNULL(ChartCount, 0)) AS FLOAT) / NULLIF(SUM(ISNULL(HrsInChart, 0)), 0) AS CPH
FROM AllVolume
GROUP BY
    [Volume_Source],
    Client,
    Segment,
    Program,
    [Coding Type],
    [Coding Iterations],
    Location,
    [Project_Year];